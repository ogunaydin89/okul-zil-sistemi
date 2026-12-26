"""Priority-aware audio engine.

Carries over the rule established in v2: a lower-priority sound can never cut off
a higher-priority one, and stop_all() always wins. Playback streams from disk via
pygame.mixer.music, so a 17 MB siren starts instantly and costs no memory.

Also supports priority-3 live PA voice announcements (optional pre-announcement
Ding-Dong chime followed by recorded voice WAV).
"""
import math
import os
import struct
import threading
import time
import wave

os.environ.setdefault("PYGAME_HIDE_SUPPORT_PROMPT", "1")

from . import store

PRIORITY = {"bell": 1, "ceremony": 2, "emergency": 3, "announcement": 3}


def ensure_chime_wav():
    """Synthesizes a clean two-tone Ding-Dong (G5 -> E5) 16-bit PCM WAV if missing."""
    os.makedirs(store.DATA, exist_ok=True)
    path = os.path.join(store.DATA, "anons_chime.wav")
    if os.path.isfile(path) and os.path.getsize(path) > 1000:
        return path
    try:
        rate = 44100
        duration = 1.15
        samples = []
        for i in range(int(rate * duration)):
            t = i / rate
            if t < 0.45:
                env = math.sin(math.pi * min(1.0, t / 0.02)) * math.exp(-3.5 * t)
                val = 0.65 * math.sin(2 * math.pi * 783.99 * t) + 0.20 * math.sin(2 * math.pi * 1567.98 * t)
            else:
                t2 = t - 0.45
                env = math.sin(math.pi * min(1.0, t2 / 0.02)) * math.exp(-3.0 * t2)
                val = 0.65 * math.sin(2 * math.pi * 659.25 * t2) + 0.20 * math.sin(2 * math.pi * 1318.51 * t2)
            s = max(-32767, min(32767, int(val * env * 28000)))
            samples.append(struct.pack("<h", s))
        with wave.open(path, "wb") as wf:
            wf.setnchannels(1)
            wf.setsampwidth(2)
            wf.setframerate(rate)
            wf.writeframes(b"".join(samples))
    except Exception:
        return ""
    return path


class AudioEngine:
    def __init__(self, on_change=None):
        self._lock = threading.RLock()
        self._priority = 0
        self._label = ""
        self._key = ""
        self._ready = False
        self._error = ""
        self._on_change = on_change or (lambda: None)
        self._mixer = None
        self._seq_token = 0

    def _ensure(self):
        if self._ready:
            return True
        try:
            import pygame
            pygame.mixer.init()
            self._mixer = pygame.mixer
            self._ready = True
            self._error = ""
        except Exception as exc:                      # no sound card, driver busy, ...
            self._error = "%s: %s" % (type(exc).__name__, exc)
            self._ready = False
        return self._ready

    def prepare(self):
        """Open the sound card at start: the first bell must not wait for it."""
        with self._lock:
            return self._ensure()

    # ---- state -------------------------------------------------------

    def _busy(self):
        if not self._ready:
            return False
        try:
            return bool(self._mixer.music.get_busy())
        except Exception:
            return False

    def _release(self):
        """Let go of the audio file.

        The mixer keeps an open handle on whatever is loaded, which stops
        Windows from replacing that file while Zil is running. Unloading once
        playback is over keeps the audio folder editable in place.
        """
        if not self._ready:
            return
        try:
            self._mixer.music.unload()
        except Exception:
            pass                                  # older pygame has no unload()

    def status(self):
        with self._lock:
            busy = self._busy()
            if not busy and self._priority and self._key != "anons_chime_wait":
                self._priority, self._label, self._key = 0, "", ""
                self._release()
            return {"playing": bool(busy or self._key == "anons_chime_wait"),
                    "label": self._label,
                    "key": self._key, "priority": self._priority,
                    "audio_error": self._error}

    # ---- playback ----------------------------------------------------

    def play(self, key, settings, source="manual"):
        """Returns (ok, message). ok=False when blocked or unplayable."""
        with self._lock:
            category = store.category_for(key)
            prio = PRIORITY.get(category, 1)

            if (self._busy() or self._key == "anons_chime_wait") and prio < self._priority:
                msg = "blocked by higher-priority audio (%s)" % (self._label or "?")
                store.log_event("blocked", key, key, msg)
                return False, msg

            if not self._ensure():
                store.log_event("error", key, key, self._error)
                return False, "audio device unavailable: " + self._error

            path = store.sound_path(settings, key)
            if not path:
                msg = "no audio file configured"
                store.log_event("error", key, key, msg)
                return False, msg
            if not os.path.isfile(path):
                msg = "file not found: " + os.path.basename(path)
                store.log_event("error", key, key, msg)
                return False, msg

            self._seq_token += 1
            vol = store.clamp_volume((settings.get("volumes") or {}).get(category), 100)
            try:
                self._release()
                self._mixer.music.load(path)
                # Explicit /100.0 with no `or` fallback: 0 must mean silent.
                self._mixer.music.set_volume(vol / 100.0)
                self._mixer.music.play()
            except Exception as exc:
                msg = "%s: %s" % (type(exc).__name__, exc)
                store.log_event("error", key, key, msg)
                return False, msg

            self._priority = prio
            self._label = key
            self._key = key
            store.log_event("played", key, key, "%s, volume %d%%" % (source, vol))
            self._on_change()
            return True, "playing"

    def play_announcement(self, wav_bytes, settings, with_chime=True, volume=None, label="Sesli Anons"):
        """Plays a live voice announcement (priority 3) with optional Ding-Dong chime."""
        if not wav_bytes or len(wav_bytes) < 44:
            return False, "empty or invalid announcement audio"

        with self._lock:
            if not self._ensure():
                store.log_event("error", "anons", label, self._error)
                return False, "audio device unavailable: " + self._error

            self._seq_token += 1
            my_token = self._seq_token
            try:
                self._mixer.music.stop()
            except Exception:
                pass
            self._release()

            os.makedirs(store.DATA, exist_ok=True)
            voice_path = os.path.join(store.DATA, "live_announcement.wav")
            try:
                with open(voice_path, "wb") as fh:
                    fh.write(wav_bytes)
            except OSError as exc:
                msg = "could not write announcement file: %s" % exc
                store.log_event("error", "anons", label, msg)
                return False, msg

            default_vol = (settings.get("volumes") or {}).get("emergency", 100)
            vol = store.clamp_volume(volume if volume is not None else default_vol, 100)
            self._priority = 3
            self._label = label
            self._key = "anons_chime_wait"

        self._on_change()

        def _sequence():
            chime_path = ensure_chime_wav()
            if with_chime and chime_path and os.path.isfile(chime_path):
                with self._lock:
                    if self._seq_token != my_token:
                        return
                    try:
                        self._release()
                        self._mixer.music.load(chime_path)
                        self._mixer.music.set_volume(vol / 100.0)
                        self._mixer.music.play()
                    except Exception:
                        pass
                # Wait for the 1.15s chime to finish before playing voice
                deadline = time.time() + 2.5
                while time.time() < deadline:
                    time.sleep(0.08)
                    with self._lock:
                        if self._seq_token != my_token:
                            return
                        if not self._busy():
                            break
                time.sleep(0.22)

            with self._lock:
                if self._seq_token != my_token:
                    return
                try:
                    self._release()
                    self._mixer.music.load(voice_path)
                    self._mixer.music.set_volume(vol / 100.0)
                    self._mixer.music.play()
                    self._key = "anons"
                    self._label = label
                    self._priority = 3
                    store.log_event("played", "anons", label, "remote announcement, volume %d%%" % vol)
                except Exception as exc:
                    self._priority, self._label, self._key = 0, "", ""
                    store.log_event("error", "anons", label, "%s: %s" % (type(exc).__name__, exc))
            self._on_change()

        threading.Thread(target=_sequence, daemon=True, name="zil-anons").start()
        return True, "playing announcement"

    def stop_all(self):
        """The override. Always succeeds, whatever is playing."""
        with self._lock:
            self._seq_token += 1
            if self._ready:
                try:
                    self._mixer.music.stop()
                except Exception:
                    pass
                self._release()
            was = self._label
            self._priority, self._label, self._key = 0, "", ""
            if was:
                store.log_event("stopped", was, was, "manual stop")
            self._on_change()
            return True
