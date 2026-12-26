"""python -B -m unittest discover -s tests

Pretend clock, pretend loudspeaker, pretend Firebase, a temporary data folder.
Nothing here plays a sound, opens a port or touches the network or data/.
"""
import base64
import io
import os
import random
import sys
import tempfile
import time
import unittest
import wave
from datetime import date, datetime, timedelta
from unittest import mock

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))
from core import audio, cloud_bridge, scheduler, store

REAL = store.load_schedule()                      # the school's own timetable, read before the folder changes


class Speaker:
    """Stands in for pygame.mixer.music."""
    def __init__(self): self.now, self.log, self.volume, self.broken = None, [], 0, False
    def load(self, p):
        if self.broken: raise RuntimeError("no sound card")
        self._p = os.path.basename(p)
    def set_volume(self, v): self.volume = v
    def play(self): self.now = self._p; self.log.append(self._p)
    def stop(self): self.now = None
    def unload(self): pass
    def get_busy(self): return self.now is not None


class Case(unittest.TestCase):
    def setUp(self):
        self.dir = tempfile.TemporaryDirectory()
        self.addCleanup(self.dir.cleanup)
        d = self.dir.name
        for name, value in dict(DATA=d, AUDIO=d, SETTINGS_PATH=d + "/s.json", SCHEDULE_PATH=d + "/p.json",
                                LOG_PATH=d + "/l.jsonl", FIRED_PATH=d + "/f.json").items():
            p = mock.patch.object(store, name, value); p.start(); self.addCleanup(p.stop)
        p = mock.patch.object(store.os, "fsync", lambda fd: None); p.start(); self.addCleanup(p.stop)   # no disk waits
        for key, (folder, _c) in store.SOUND_KINDS.items():
            os.makedirs(os.path.join(d, folder), exist_ok=True)
            open(os.path.join(d, folder, key + ".wav"), "wb").close()
        self.settings = {"enabled": True, "catchup_seconds": 90, "melodies": {k: k + ".wav" for k in store.SOUND_KINDS},
                         "volumes": {"bell": 100, "ceremony": 100, "emergency": 100}}
        self.speaker = Speaker()
        self.engine = self.new_engine()

    def new_engine(self):
        e = audio.AudioEngine()
        e._mixer, e._ready = mock.Mock(music=self.speaker), True
        return e

    def new_scheduler(self, schedule, now):
        s = scheduler.Scheduler(self.engine, lambda: self.settings, lambda: schedule)
        s._fired_day, s._fired = now.date().isoformat(), store.load_fired(now.date().isoformat())
        return s


class TheTimetable(Case):
    def run_day(self, d, step=1, start=(0, 0), stop=(23, 59)):
        rung, now = [], datetime(d.year, d.month, d.day, *start)
        end, s = datetime(d.year, d.month, d.day, *stop), self.new_scheduler(REAL, now)
        while now <= end:
            ev = s.tick(now)
            if ev: rung.append((ev["time"], ev["key"], now)); self.speaker.stop()
            now += timedelta(seconds=step)
        return rung

    def test_every_bell_of_a_week_rings_once_and_on_time(self):
        for i in range(7):
            d = date(2026, 12, 14) + timedelta(days=i)
            due = scheduler.events_for(REAL, d)
            rung = self.run_day(d, start=(8, 0), stop=(18, 0))
            self.assertEqual([(t, k) for t, k, _ in rung], [(e["time"], e["key"]) for e in due], d)
            for (t, _k, at), e in zip(rung, due): self.assertLessEqual((at - e["when"]).total_seconds(), 1)

    def test_a_school_day_has_bells_and_a_holiday_has_none(self):
        self.assertGreater(len(scheduler.events_for(REAL, date(2026, 12, 14))), 20)
        self.assertEqual(scheduler.events_for(REAL, date(2026, 10, 29)), [])

    def test_a_restart_never_rings_a_bell_twice_and_never_loses_one(self):
        rnd, d = random.Random(26), date(2026, 12, 14)
        due = [(e["time"], e["key"]) for e in scheduler.events_for(REAL, d)]
        for _ in range(12):
            if os.path.exists(store.FIRED_PATH): os.remove(store.FIRED_PATH)
            now, rung = datetime(2026, 12, 14, 8, 0), []
            s = self.new_scheduler(REAL, now)
            while now < datetime(2026, 12, 14, 17, 30):
                if rnd.random() < .003:
                    now += timedelta(seconds=rnd.randint(1, 80)); s = self.new_scheduler(REAL, now)
                ev = s.tick(now)
                if ev: rung.append((ev["time"], ev["key"])); self.speaker.stop()
                now += timedelta(seconds=rnd.choice((1, 1, 2, 5)))
            self.assertEqual(rung, due)

    def test_a_bell_more_than_90_seconds_late_is_left_out(self):
        first = scheduler.events_for(REAL, date(2026, 12, 14))[0]["when"]
        s = self.new_scheduler(REAL, first)
        self.assertIsNone(s.tick(first + timedelta(seconds=91)))

    def test_paused_bells_stay_silent(self):
        self.settings["enabled"] = False
        self.assertEqual(self.run_day(date(2026, 12, 14), step=20), [])

    def test_no_bell_waits_for_another_that_cannot_play(self):
        for i in range(7):
            w = [e["when"] for e in scheduler.events_for(REAL, date(2026, 12, 14) + timedelta(days=i))]
            for a, b in zip(w, w[1:]): self.assertGreater((b - a).total_seconds(), 90)

    def test_a_damaged_timetable_row_never_crashes(self):
        rnd = random.Random(7)
        junk = [None, "", "25:00", "8", "08:25:00", 5, "aa:bb", "08:25"]
        for _ in range(2000):
            sch = {"weekly": {n: [{"time": rnd.choice(junk), "type": "student"} for _ in range(3)] for n in store.DAYS},
                   "holidays": [], "overrides": [], "ceremonies": []}
            try: out = scheduler.events_for(sch, date(2026, 12, 14))
            except Exception as exc: self.fail("%r: %s" % (exc, sch["weekly"]["Monday"]))
            self.assertTrue(all(e["time"] == "08:25" for e in out))


class TheSound(Case):
    def test_order_of_importance_and_stop(self):
        e, s = self.engine, self.settings
        self.assertTrue(e.play("em_fire", s)[0]); self.assertFalse(e.play("student", s)[0]); self.assertFalse(e.play("anthem_only", s)[0])
        e.stop_all(); self.assertIsNone(self.speaker.now); self.assertTrue(e.play("student", s)[0]); self.assertTrue(e.play("anthem_only", s)[0])

    def test_volume_zero_is_silent(self):
        self.settings["volumes"]["bell"] = 0; self.engine.play("exit", self.settings); self.assertEqual(self.speaker.volume, 0)

    def test_a_broken_sound_card_is_reported_and_does_not_crash(self):
        self.speaker.broken = True; ok, msg = self.engine.play("student", self.settings)
        self.assertFalse(ok); self.assertIn("no sound card", msg)


def recording(seconds=1):
    b = io.BytesIO()
    with wave.open(b, "wb") as w: w.setnchannels(1); w.setsampwidth(2); w.setframerate(16000); w.writeframes(b"\0\0" * 16000 * seconds)
    return base64.b64encode(b.getvalue()).decode()


class Cloud(cloud_bridge.CloudBridge):
    """The real bridge; only the two network calls are replaced."""
    def __init__(self, case):
        super().__init__(case.engine, None, lambda: case.settings, lambda: REAL, None)
        self.doc, self.state, self.sent, self.version, self.newer = {}, {}, 0, 0, None
        self._boot_sync = False
    def put(self, **f):
        t = int(time.time() * 1000); self.version += 1
        self.doc = dict({"cmdId": "c%d" % self.version, "createdAt": t, "expiresAt": t + 20000}, **f)
    def _patch_doc(self, cfg, token, path, fields, mask_fields=None, version=""):
        if path.endswith("state"): self.state = fields; return 200
        if self.newer: self.put(**self.newer); self.newer = None
        if version and version != str(self.version): raise RuntimeError("409")
        self.doc.update(fields); self.version += 1; return 200
    def poll(self):
        doc = dict(self.doc); self._cmd_version = str(self.version)
        self.sent += len(doc.get("audioBase64") or "")
        r = self._execute_command({}, "t", doc); self._clear_audio({}, "t", doc)
        return r


class ThePhone(Case):
    def setUp(self):
        super().setUp()
        self.cloud = Cloud(self)
        p = mock.patch.object(self.engine, "play_announcement", side_effect=lambda *a, **k: (True, "playing")); self.announce = p.start(); self.addCleanup(p.stop)

    def test_every_sound_can_be_rung_at_any_hour(self):
        class Night(datetime):
            @classmethod
            def now(cls, tz=None): return cls(2026, 12, 14, 2, 0)
        for clock in (Night, datetime):
            with mock.patch.object(cloud_bridge, "datetime", clock):
                for key in store.SOUND_KINDS:
                    self.engine.stop_all(); self.cloud.put(action="play", key=key)
                    self.assertTrue(self.cloud.poll().startswith("ok"), key); self.assertEqual(self.speaker.now, key + ".wav")

    def test_no_limit_on_sirens_and_announcements(self):
        for _ in range(6):
            self.cloud.put(action="play", key="em_fire"); self.assertTrue(self.cloud.poll().startswith("ok"))
            self.cloud.put(action="announce", audioBase64=recording()); self.assertTrue(self.cloud.poll().startswith("ok"))

    def test_a_command_is_carried_out_once(self):
        self.cloud.put(action="play", key="student"); self.cloud.poll()
        for _ in range(5): self.assertIsNone(self.cloud.poll())
        self.assertEqual(self.speaker.log, ["student.wav"])

    def test_old_commands_and_leftovers_never_ring(self):
        self.cloud.put(action="play", key="student", createdAt=int(time.time() * 1000) - 60000, expiresAt=int(time.time() * 1000) - 40000)
        self.assertEqual(self.cloud.poll(), "expired-skipped")
        self.cloud._boot_sync = True; self.cloud.put(action="play", key="em_fire"); self.assertEqual(self.cloud.poll(), "boot-skipped")
        self.assertEqual(self.speaker.log, [])

    def test_stop_always_works(self):
        for key in store.SOUND_KINDS:
            self.engine.play(key, self.settings); self.cloud.put(action="stop"); self.cloud.poll(); self.assertIsNone(self.speaker.now)

    def test_a_recording_is_downloaded_once_even_when_refused(self):
        for bad in (dict(expiresAt=1), dict(audioBase64="AAAA"), {}):
            self.cloud.put(**dict(dict(action="announce", audioBase64=recording()), **bad)); size = len(self.cloud.doc["audioBase64"])
            self.cloud.sent = 0
            for _ in range(10): self.cloud.poll()
            self.assertEqual(self.cloud.sent, size)

    def test_clearing_a_recording_never_wipes_a_newer_command(self):
        self.cloud.put(action="announce", audioBase64=recording()); self.cloud.newer = dict(action="play", key="em_fire")
        self.cloud.poll(); self.assertEqual(self.cloud.doc["action"], "play"); self.cloud.poll(); self.assertEqual(self.speaker.now, "em_fire.wav")


if __name__ == "__main__":
    unittest.main()
