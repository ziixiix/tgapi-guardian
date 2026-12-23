"""test_guardian_state.py — 本地状态存储测试

Tests for guardian_state.py (STEP 2 local state layer).

Run: python3 tests/test_guardian_state.py
(or: python3 -m unittest tests.test_guardian_state -v, from the repo root)

No network, no live services, no real sessions: every test uses a
fresh LocalState in a tmp dir. The migration tool's own --selftest is
exercised as a subprocess in TestMigrationSelftest.
"""
import json
import os
import subprocess
import sys
import tempfile
import threading
import time
import unittest

REPO_DIR = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
sys.path.insert(0, REPO_DIR)

import guardian_state as gs

PHONE = "447700906789"
PHONE2 = "266700900000"


def fresh_state(testcase):
    d = tempfile.mkdtemp(prefix="guardian-state-test-")
    testcase.addCleanup(__import__("shutil").rmtree, d, True)
    return gs.LocalState(os.path.join(d, "guardian_state.json"))


class TestPrimitives(unittest.TestCase):
    def test_put_get_delete_keys_round_trip(self):
        s = fresh_state(self)
        self.assertIsNone(s.get("nope"))
        self.assertEqual(s.keys(), [])
        s.put("accounts", '[{"phone": "1"}]')
        s.put("b", "2")
        s.put("acct:1:settings", "{}")
        self.assertEqual(s.get("accounts"), '[{"phone": "1"}]')
        self.assertEqual(s.keys(), ["accounts", "acct:1:settings", "b"])
        self.assertEqual(s.keys("acct:"), ["acct:1:settings"])
        self.assertTrue(s.delete("b"))
        self.assertFalse(s.delete("b"))
        self.assertIsNone(s.get("b"))
        self.assertEqual(s.keys(), ["accounts", "acct:1:settings"])

    def test_put_rejects_non_string(self):
        s = fresh_state(self)
        with self.assertRaises(TypeError):
            s.put("k", {"not": "a string"})
        with self.assertRaises(TypeError):
            s.put("k", 123)

    def test_atomic_persistence_across_restart(self):
        d = tempfile.mkdtemp(prefix="guardian-state-restart-")
        self.addCleanup(__import__("shutil").rmtree, d, True)
        path = os.path.join(d, "guardian_state.json")
        s1 = gs.LocalState(path)
        s1.put("accounts", json.dumps([{"phone": PHONE, "name": "main"}]))
        s1.put("onboard", "[]")
        # The file on disk is valid JSON right now, not a half-write.
        with open(path, encoding="utf-8") as fh:
            on_disk = json.load(fh)
        self.assertEqual(on_disk["accounts"],
                         json.dumps([{"phone": PHONE, "name": "main"}]))
        s2 = gs.LocalState(path)  # simulated restart
        self.assertEqual(s2.get("accounts"), s1.get("accounts"))
        self.assertEqual(s2.get("onboard"), "[]")
        self.assertEqual(s2.keys(), s1.keys())

    def test_corrupt_file_falls_back_to_bak(self):
        d = tempfile.mkdtemp(prefix="guardian-state-bak-")
        self.addCleanup(__import__("shutil").rmtree, d, True)
        path = os.path.join(d, "guardian_state.json")
        s = gs.LocalState(path)
        s.put("a", "1")
        s.put("b", "2")  # second write rotates the first good file to .bak
        with open(path, "w", encoding="utf-8") as fh:
            fh.write("{not json")
        s2 = gs.LocalState(path)
        self.assertTrue(s2.recovered_from_bak)
        self.assertEqual(s2.get("a"), "1")

    def test_corrupt_file_no_backup_raises(self):
        d = tempfile.mkdtemp(prefix="guardian-state-corrupt-")
        self.addCleanup(__import__("shutil").rmtree, d, True)
        path = os.path.join(d, "guardian_state.json")
        with open(path, "w", encoding="utf-8") as fh:
            fh.write("{not json")
        with self.assertRaises(ValueError):
            gs.LocalState(path)

    def test_selftest_write(self):
        s = fresh_state(self)
        self.assertTrue(s.selftest_write())
        self.assertIsNone(s.get("health_check_local"))

    def test_cas_semantics(self):
        s = fresh_state(self)
        # First write from None.
        r = s.cas("accounts", lambda old: (
            json.dumps([{"phone": PHONE}]) if old is None else None, "created"))
        self.assertTrue(r["ok"])
        self.assertEqual(r["result"], "created")
        self.assertTrue(r["changed"])
        # Conflicting update applied once: fn sees the fresh value.
        seen = []

        def _append(old):
            lst = json.loads(old)
            seen.append(list(lst))
            lst.append({"phone": PHONE2})
            return json.dumps(lst), len(lst)

        r = s.cas("accounts", _append)
        self.assertEqual(r["result"], 2)
        self.assertEqual(len(seen[0]), 1)
        self.assertEqual(len(json.loads(s.get("accounts"))), 2)
        # fn returning None aborts without writing.
        r = s.cas("accounts", lambda old: None)
        self.assertFalse(r["changed"])
        self.assertEqual(len(json.loads(s.get("accounts"))), 2)
        # new None deletes the key.
        r = s.cas("accounts", lambda old: (None, "gone"))
        self.assertEqual(r["result"], "gone")
        self.assertIsNone(s.get("accounts"))
        # A raising fn writes nothing.
        s.put("k", "v")

        def _boom(old):
            raise RuntimeError("boom")

        with self.assertRaises(RuntimeError):
            s.cas("k", _boom)
        self.assertEqual(s.get("k"), "v")

    def test_concurrent_writers_no_lost_update(self):
        s = fresh_state(self)
        s.put("counter", "0")
        errors = []

        def worker():
            try:
                for _ in range(25):
                    s.cas("counter", lambda old: (
                        str(int(old) + 1), None))
            except Exception as e:  # noqa: BLE001 - record and fail below
                errors.append(e)

        threads = [threading.Thread(target=worker) for _ in range(8)]
        for t in threads:
            t.start()
        for t in threads:
            t.join()
        self.assertEqual(errors, [])
        self.assertEqual(s.get("counter"), "200")
        # The file is never corrupt after heavy concurrent writes.
        with open(s.path, encoding="utf-8") as fh:
            json.load(fh)

    def test_reload_picks_up_external_change(self):
        s = fresh_state(self)
        s.put("a", "1")
        with open(s.path, encoding="utf-8") as fh:
            data = json.load(fh)
        data["a"] = "2"
        with open(s.path, "w", encoding="utf-8") as fh:
            json.dump(data, fh)
        s.reload()
        self.assertEqual(s.get("a"), "2")


class TestAccountsAndSettings(unittest.TestCase):
    def test_accounts_helpers(self):
        s = fresh_state(self)
        self.assertEqual(gs.get_accounts(s), [])
        gs.save_accounts(s, [{"phone": PHONE, "name": "main"},
                             {"phone": "bad!", "name": "x"},
                             {"phone": PHONE2, "name": ""}])
        accts = gs.get_accounts(s)
        self.assertEqual([a["phone"] for a in accts], [PHONE, PHONE2])
        r = gs.mutate_accounts(s, lambda lst: {
            "next": [a for a in lst if a["phone"] != PHONE2],
            "result": "removed"})
        self.assertTrue(r["ok"])
        self.assertEqual(r["result"], "removed")
        self.assertEqual([a["phone"] for a in gs.get_accounts(s)], [PHONE])

    def test_settings_defaults_and_read_validation(self):
        s = fresh_state(self)
        self.assertEqual(gs.get_settings(s, PHONE), gs.DEFAULT_SETTINGS)
        # Out-of-range stored values fall back to the default (Worker
        # getSettings ignores them — it does NOT clamp).
        s.put("acct:%s:settings" % PHONE, json.dumps({
            "auto_code_after": 99999, "auto_revoke_after": 99999,
            "alerts_enabled": "yes", "pause_until": -5}))
        got = gs.get_settings(s, PHONE)
        self.assertEqual(got["auto_code_after"], 300)
        self.assertEqual(got["auto_revoke_after"], 600)
        self.assertIs(got["alerts_enabled"], True)
        self.assertEqual(got["pause_until"], 0)
        # Valid stored values (incl. numeric strings, like JS Number()).
        s.put("acct:%s:settings" % PHONE, json.dumps({
            "auto_code_after": "120", "auto_revoke_after": 3600,
            "alerts_enabled": False, "pause_until": -1}))
        got = gs.get_settings(s, PHONE)
        self.assertEqual(got["auto_code_after"], 120)
        self.assertEqual(got["auto_revoke_after"], 3600)
        self.assertIs(got["alerts_enabled"], False)
        self.assertEqual(got["pause_until"], -1)
        # Corrupt stored JSON -> defaults, like the Worker try/catch.
        s.put("acct:%s:settings" % PHONE, "{broken")
        self.assertEqual(gs.get_settings(s, PHONE), gs.DEFAULT_SETTINGS)

    def test_settings_bounds_reject_like_worker(self):
        s = fresh_state(self)
        # /guard-settings rejects non-integer / out-of-range values.
        for bad in (-1, 3601, 300.5, True, "abc"):
            with self.assertRaises(ValueError, msg=repr(bad)):
                gs.apply_settings_update(s, PHONE, {"auto_code_after": bad})
        with self.assertRaises(ValueError):
            gs.apply_settings_update(s, PHONE, {"alerts_enabled": "yes"})
        # Boundaries pass; unknown keys are ignored.
        out = gs.apply_settings_update(
            s, PHONE, {"auto_code_after": 60, "auto_revoke_after": 3600,
                       "alerts_enabled": False, "surprise": 1})
        self.assertEqual(out["auto_code_after"], 60)
        self.assertEqual(out["auto_revoke_after"], 3600)
        self.assertIs(out["alerts_enabled"], False)
        self.assertNotIn("surprise", out)
        self.assertEqual(gs.get_settings(s, PHONE), out)

    def test_sustain_set_clear_mode(self):
        s = fresh_state(self)
        self.assertIsNone(gs.get_sustain(s, PHONE))
        rec = gs.set_sustain(s, PHONE, 30)
        self.assertEqual(rec["minutes"], 30)
        self.assertEqual(rec["mode"], "once")
        self.assertEqual(rec["remaining"], 1)
        self.assertEqual(rec["total"], 1)
        self.assertIn("trigger_at", rec)
        self.assertEqual(gs.get_sustain(s, PHONE), rec)
        # Mode changes keep the record; loop has null remaining/total.
        rec2 = gs.set_sustain_mode(s, PHONE, "loop")
        self.assertEqual(rec2["mode"], "loop")
        self.assertIsNone(rec2["remaining"])
        self.assertIsNone(rec2["total"])
        rec3 = gs.set_sustain_mode(s, PHONE, "count", 5)
        self.assertEqual((rec3["mode"], rec3["remaining"], rec3["total"]),
                         ("count", 5, 5))
        self.assertIsNone(gs.set_sustain_mode(s, PHONE2, "loop"))
        # Clamping mirrors /guard-sustain: 0 -> 1, huge -> 1440.
        self.assertEqual(gs.set_sustain(s, PHONE, 0)["minutes"], 1)
        self.assertEqual(gs.set_sustain(s, PHONE, 99999)["minutes"], 1440)
        self.assertEqual(gs.set_sustain(s, PHONE, 45, "bogus")["mode"], "once")
        self.assertTrue(gs.clear_sustain(s, PHONE))
        self.assertIsNone(gs.get_sustain(s, PHONE))

    def test_removed_tombstones(self):
        s = fresh_state(self)
        self.assertEqual(gs.get_removed(s), [])
        gs.add_removed(s, PHONE)
        gs.add_removed(s, PHONE)  # duplicate: no second entry
        gs.add_removed(s, PHONE2)
        removed = gs.get_removed(s)
        self.assertEqual([r["phone"] for r in removed], [PHONE, PHONE2])
        self.assertTrue(all(r["at"] > 0 for r in removed))
        # Legacy plain-string entries normalise to {phone, at: 0}.
        s.put("removed_accounts", json.dumps([PHONE, {"phone": PHONE2}]))
        removed = gs.get_removed(s)
        self.assertEqual(removed[0], {"phone": PHONE, "at": 0})
        # /pending surfaces only <1 h-old tombstones.
        old = int(time.time() * 1000) - 2 * 3600 * 1000
        s.put("removed_accounts", json.dumps([
            {"phone": PHONE, "at": old}, {"phone": PHONE2, "at": 0}]))
        self.assertEqual(gs.prune_removed(s), [PHONE2])
        self.assertEqual([r["phone"] for r in gs.get_removed(s)], [PHONE2])

    def test_pending_removal_slot(self):
        s = fresh_state(self)
        self.assertIsNone(gs.get_pending_removal(s))
        gs.set_pending_removal(s, {"phone": PHONE, "at": 123})
        self.assertEqual(gs.get_pending_removal(s),
                         {"phone": PHONE, "at": 123})
        gs.set_pending_removal(s, None)
        self.assertIsNone(gs.get_pending_removal(s))


class TestAlertsAndFlood(unittest.TestCase):
    def test_alerts_append_read_clear_30_cap(self):
        s = fresh_state(self)
        self.assertEqual(gs.get_alerts(s, PHONE), [])
        for i in range(35):
            gs.append_alert(s, PHONE,
                            "[2026-12-07T10:%02d:00.000Z] event %d" % (i, i))
        lines = gs.get_alerts(s, PHONE)
        self.assertEqual(len(lines), 30)
        # Newest first: the last appended line comes first.
        self.assertIn("event 34", lines[0])
        self.assertIn("event 5", lines[-1])
        self.assertEqual(len(gs.get_alerts(s, PHONE, limit=15)), 15)
        n = gs.clear_alerts(s, PHONE)
        self.assertEqual(n, 35)
        self.assertEqual(gs.get_alerts(s, PHONE), [])
        self.assertEqual(s.get("acct:%s:alerts" % PHONE), "")

    def test_alerts_prune_30_day_retention(self):
        s = fresh_state(self)
        gs.append_alert(s, PHONE, "[2020-01-01T00:00:00.000Z] ancient")
        gs.append_alert(s, PHONE, "[2026-12-07T10:00:00.000Z] fresh")
        self.assertEqual(gs.get_alerts(s, PHONE),
                         ["[2026-12-07T10:00:00.000Z] fresh"])

    def test_flood_probe_and_result(self):
        s = fresh_state(self)
        self.assertIsNone(gs.get_flood_probe(s, PHONE))
        self.assertIsNone(gs.get_flood_probe_result(s, PHONE))
        gs.put_flood_probe(s, PHONE, {"requested_at": "2026-12-07T10:00:00.000Z"})
        self.assertEqual(gs.get_flood_probe(s, PHONE),
                         {"requested_at": "2026-12-07T10:00:00.000Z"})
        gs.put_flood_probe_result(s, PHONE, {"at": "2026-12-07T10:05:00.000Z",
                                             "lifted": False, "detail": "x"})
        self.assertFalse(gs.get_flood_probe_result(s, PHONE)["lifted"])
        gs.put_flood_probe(s, PHONE, None)
        self.assertIsNone(gs.get_flood_probe(s, PHONE))

    def test_flood_triggers_window_and_estimate(self):
        s = fresh_state(self)
        self.assertEqual(gs.get_flood_triggers(s, PHONE), [])
        self.assertEqual(gs.estimate_hours_for_count(1), 1)
        self.assertEqual(gs.estimate_hours_for_count(3), 1)
        self.assertEqual(gs.estimate_hours_for_count(4), 6)
        self.assertEqual(gs.estimate_hours_for_count(9), 24)
        now = int(time.time() * 1000)
        self.assertEqual(gs.append_flood_trigger(
            s, PHONE, gs._iso_from_ms(now)), 1)
        # A trigger from 25 h ago is pruned out of the 24 h window.
        old = gs._iso_from_ms(now - 25 * 3600 * 1000)
        s.put("acct:%s:flood_triggers" % PHONE,
              json.dumps([old, gs._iso_from_ms(now)]))
        self.assertEqual(gs.append_flood_trigger(
            s, PHONE, gs._iso_from_ms(now)), 2)

    def test_code_frozen(self):
        s = fresh_state(self)
        self.assertIsNone(gs.get_code_frozen(s, PHONE))
        rec = {"event_id": "e1", "frozen_at": "2026-12-07T10:00:00.000Z",
               "triggered": True}
        gs.put_code_frozen(s, PHONE, rec)
        self.assertEqual(gs.get_code_frozen(s, PHONE), rec)
        gs.clear_code_frozen(s, PHONE)
        self.assertIsNone(gs.get_code_frozen(s, PHONE))
        s.put("acct:%s:code_frozen" % PHONE, "{broken")
        self.assertEqual(gs.get_code_frozen(s, PHONE), {"broken": True})


class TestOnboardAndRateLimit(unittest.TestCase):
    def test_onboard_list_crud(self):
        s = fresh_state(self)
        self.assertEqual(gs.get_onboard_list(s), [])
        rec = {"phone": PHONE, "name": "main", "state": "pending_send",
               "mode": "code", "created_at": "2026-12-07T10:00:00.000Z"}
        gs.put_onboard(s, PHONE, rec)
        self.assertEqual(gs.get_onboard(s, PHONE), rec)
        rec2 = dict(rec, state="code_sent")
        gs.put_onboard(s, PHONE, rec2)
        self.assertEqual(len(gs.get_onboard_list(s)), 1)
        self.assertEqual(gs.get_onboard(s, PHONE)["state"], "code_sent")
        self.assertIsNone(gs.get_onboard(s, PHONE2))
        self.assertTrue(gs.delete_onboard(s, PHONE))
        self.assertFalse(gs.delete_onboard(s, PHONE))
        self.assertEqual(gs.get_onboard_list(s), [])

    def test_onboard_result_and_qr(self):
        s = fresh_state(self)
        self.assertIsNone(gs.get_onboard_result(s, PHONE))
        self.assertIsNone(gs.get_onboard_qr(s, PHONE))
        gs.put_onboard_result(s, PHONE, {"state": "done", "detail": "",
                                         "at": 1790000000000})
        self.assertEqual(gs.get_onboard_result(s, PHONE)["state"], "done")
        gs.put_onboard_qr(s, PHONE, "iVBORw0KGgoAAAANSUhEUg==")
        qr = gs.get_onboard_qr(s, PHONE)
        self.assertEqual(qr["image"], "iVBORw0KGgoAAAANSUhEUg==")
        self.assertIn("at", qr)
        gs.put_onboard_qr(s, PHONE, None)
        self.assertIsNone(gs.get_onboard_qr(s, PHONE))

    def test_rate_limit_cooldown_and_hourly_cap(self):
        s = fresh_state(self)
        base = 1790000000000
        # First send passes; an immediate second hits the 60 s cooldown.
        self.assertEqual(gs.check_rate_limit(s, PHONE, now_ms=base),
                         {"ok": True})
        r = gs.check_rate_limit(s, PHONE, now_ms=base + 1000)
        self.assertFalse(r["ok"])
        self.assertEqual(r["error"], "rate_limited")
        self.assertEqual(r["retry_after_s"], 59)
        # A failing check does not record a send.
        self.assertEqual(gs.check_rate_limit(s, PHONE, now_ms=base + 61000),
                         {"ok": True})
        # Five sends inside the hour, then the hourly cap bites.
        t = base + 3600000  # fresh hour: old entries pruned
        import json as _json
        s.put("miniapp_rl:%s" % PHONE,
              _json.dumps([t + i * 30000 for i in range(10)]))
        r = gs.check_rate_limit(s, PHONE, now_ms=t + 10 * 30000)
        self.assertFalse(r["ok"])
        self.assertIn("一小时内", r["detail"])
        self.assertGreater(r["retry_after_s"], 0)
        # The hourly cap is checked BEFORE the cooldown (Worker order):
        # even 61 s after the last send, the cap still wins.
        r2 = gs.check_rate_limit(s, PHONE, now_ms=t + 11 * 30000)
        self.assertFalse(r2["ok"])
        self.assertIn("一小时内", r2["detail"])
        # Another phone is unaffected.
        self.assertEqual(gs.check_rate_limit(s, PHONE2, now_ms=t),
                         {"ok": True})

    def test_rate_limit_corrupt_log_recovers(self):
        s = fresh_state(self)
        s.put("miniapp_rl:%s" % PHONE, "not json")
        self.assertEqual(gs.check_rate_limit(s, PHONE), {"ok": True})


class TestPendingCodeAndAccountData(unittest.TestCase):
    def test_pending_and_code_lists(self):
        s = fresh_state(self)
        self.assertEqual(gs.get_pending_list(s, PHONE), [])
        self.assertEqual(gs.get_code_events(s, PHONE), [])
        pending = [{"hash": "h1", "device": "d1", "status": "pending"},
                   {"hash": "h2", "device": "d2", "status": "pending"}]
        gs.save_pending_list(s, PHONE, pending)
        self.assertEqual(gs.get_pending_list(s, PHONE), pending)
        codes = [{"id": "c1", "status": "pending"},
                 {"id": "c2", "status": "pending"}]
        gs.save_code_events(s, PHONE, codes)
        self.assertEqual(gs.get_code_events(s, PHONE), codes)
        r = gs.mutate_pending_list(
            s, PHONE, lambda items: {
                "next": [i for i in items if i["hash"] != "h1"],
                "result": "kept-one"})
        self.assertEqual(r["result"], "kept-one")
        self.assertEqual([i["hash"] for i in gs.get_pending_list(s, PHONE)],
                         ["h2"])
        r = gs.mutate_code_events(
            s, PHONE, lambda items: {
                "next": [dict(i, status="done") for i in items],
                "result": "all-done"})
        self.assertEqual(r["result"], "all-done")
        self.assertTrue(all(i["status"] == "done"
                            for i in gs.get_code_events(s, PHONE)))

    def test_heartbeat_sessions(self):
        s = fresh_state(self)
        self.assertIsNone(gs.get_heartbeat(s, PHONE))
        self.assertIsNone(gs.get_sessions(s, PHONE))
        gs.put_heartbeat(s, PHONE, "2026-12-07T10:00:00.000Z")
        gs.put_sessions(s, PHONE, [{"device": "d1"}])
        self.assertEqual(gs.get_heartbeat(s, PHONE),
                         "2026-12-07T10:00:00.000Z")
        self.assertEqual(gs.get_sessions(s, PHONE), [{"device": "d1"}])

    def test_delete_and_migrate_account_data(self):
        s = fresh_state(self)
        gs.save_settings(s, PHONE, dict(gs.DEFAULT_SETTINGS))
        gs.set_sustain(s, PHONE, 30)
        gs.put_flood_probe(s, PHONE, {"requested_at": "2026-12-07T10:00:00.000Z"})
        gs.append_alert(s, PHONE, "[2026-12-07T10:00:00.000Z] x")
        gs.save_pending_list(s, PHONE, [{"hash": "h1", "status": "pending"}])
        gs.save_code_events(s, PHONE, [{"id": "c1", "status": "pending"}])
        moved = gs.migrate_account_data(s, PHONE, PHONE2)
        # settings, sustain, flood_probe, alerts, pending_index,
        # pending:h1, code_index, code:c1 = 8 keys moved.
        self.assertEqual(moved, 8)
        self.assertEqual(gs.get_settings(s, PHONE2), gs.DEFAULT_SETTINGS)
        self.assertIsNotNone(gs.get_sustain(s, PHONE2))
        self.assertEqual(len(gs.get_pending_list(s, PHONE2)), 1)
        self.assertEqual(len(gs.get_code_events(s, PHONE2)), 1)
        self.assertEqual(gs.get_alerts(s, PHONE2), ["[2026-12-07T10:00:00.000Z] x"])
        self.assertEqual(s.keys("acct:%s:" % PHONE), [])
        # Delete removes everything, including sustain/flood keys the
        # Worker's deleteAccountData forgot.
        gs.put_flood_probe_result(s, PHONE2, {"at": "x", "lifted": True})
        gs.append_flood_trigger(s, PHONE2, "2026-12-07T10:00:00.000Z")
        n = gs.delete_account_data(s, PHONE2)
        self.assertGreater(n, 0)
        self.assertEqual(s.keys("acct:%s:" % PHONE2), [])
        self.assertEqual(gs.migrate_account_data(s, PHONE, PHONE2), 0)


class TestCodeSchemeSettings(unittest.TestCase):
    def test_scheme_defaults_and_update(self):
        s = fresh_state(self)
        out = gs.get_settings(s, PHONE)
        self.assertEqual(out["code_action"], "flood")
        self.assertEqual(out["code_breaker_window_min"], 10)
        self.assertEqual(out["code_breaker_threshold"], 3)
        self.assertFalse(out["code_sync"])
        out = gs.apply_settings_update(s, PHONE, {
            "auto_code_after": 0, "code_action": "invalidate",
            "code_breaker_window_min": 5, "code_breaker_threshold": 2,
            "code_sync": True})
        self.assertEqual(out["auto_code_after"], 0)
        self.assertEqual(out["code_action"], "invalidate")
        self.assertEqual(gs.get_settings(s, PHONE), out)
        for bad in ({"auto_code_after": 3601}, {"auto_code_after": -1}, {"code_action": "x"},
                    {"code_breaker_window_min": 0},
                    {"code_breaker_threshold": 21},
                    {"code_sync": "yes"}):
            with self.assertRaises(ValueError):
                gs.apply_settings_update(s, PHONE, bad)


if __name__ == "__main__":
    unittest.main(verbosity=2)
