import configparser
import datetime as dt
import unittest

import domainwatch as w


class T(unittest.TestCase):
    def test_dates(self):
        for text, want in [("2027-03-08T19:12:48Z", "2027-03-08T19:12:48"), ("2027-May-07.", "2027-05-07"),
                           ("2027. 02. 28.", "2027-02-28"), ("Connected (2027/09/30)", "2027-09-30"),
                           ("31-Jul-2027", "2027-07-31"), ("20/03/2027 23:59:59", "2027-03-20T23:59:59"),
                           ("20270320", "2027-03-20")]:
            self.assertTrue(w.parse_date(text).startswith(want), text)

    def test_whois(self):
        self.assertEqual(w.parse_whois("Expires on..............: 2027-May-07.\n")[1][:10], "2027-05-07")
        self.assertEqual(w.parse_whois("[State]                         Connected (2027/09/30)\n")[1][:10], "2027-09-30")
        self.assertFalse(w.parse_whois("No match for domain X")[0])
        self.assertFalse(w.parse_whois("Domain: x.de\nStatus: free\n")[0])
        self.assertEqual(w.parse_whois("Domain Status: pendingDelete https://icann.org/epp#x\n")[2], ["pending delete"])
        with self.assertRaises(w.LookupFailed):
            w.parse_whois("Quota exceeded")

    def test_alerts(self):
        cfg = configparser.ConfigParser()
        cfg["check"] = {"thresholds": "30 14 7 3 1"}
        db, sent = w.open_db(":memory:"), []
        send = lambda c, title, *a: sent.append(title)

        def put(days, status="active"):
            exp = (dt.datetime.now(w.UTC).replace(microsecond=0) + dt.timedelta(days=days, hours=1)).isoformat()
            db.execute("INSERT INTO domains(domain,score,seen) VALUES('a.com',1,1) ON CONFLICT DO NOTHING")
            db.execute("UPDATE domains SET expires=?, status=?", (exp, status))
            return exp

        def run():
            sent.clear()
            w.send_alerts(db, cfg, send)
            return len(sent)

        put(40); self.assertEqual(run(), 0)
        exp = put(29); self.assertEqual(run(), 1)
        self.assertEqual(run(), 0)                      # ayni esik tekrar bildirilmez
        db.execute("UPDATE domains SET alert_level=30, alert_expires=expires")
        exp = put(6); db.execute("UPDATE domains SET alert_expires=?", (exp,))
        self.assertEqual(run(), 1)                      # daha dar esik
        put(370); self.assertEqual(run(), 0)            # yenilendi
        put(-5, "redemption period"); self.assertEqual(run(), 1); self.assertIn("kurtarma", sent[0])
        self.assertEqual(run(), 0)
        put(-40, "available"); self.assertEqual(run(), 1); self.assertIn("BOŞA", sent[0])
        put(370); self.assertEqual(run(), 1); self.assertIn("normale", sent[0])

    def test_only_available(self):
        cfg = configparser.ConfigParser()
        cfg["check"], cfg["ntfy"] = {"thresholds": "30"}, {"alerts": "available"}
        db, sent = w.open_db(":memory:"), []
        exp = (dt.datetime.now(w.UTC) + dt.timedelta(days=5)).isoformat()
        db.execute("INSERT INTO domains(domain,score,seen,expires) VALUES('a.com',1,1,?)", (exp,))
        for status, total in [("active", 0), ("redemption period", 0), ("pending delete", 0),
                              ("available", 1), ("available", 1), ("active", 2)]:
            db.execute("UPDATE domains SET status=?", (status,))
            w.send_alerts(db, cfg, lambda c, title, *a: sent.append(title))
            self.assertEqual(len(sent), total, status)

    def test_failed_send_is_retried(self):
        cfg = configparser.ConfigParser()
        cfg["check"] = {"thresholds": "30"}
        db = w.open_db(":memory:")
        exp = (dt.datetime.now(w.UTC) + dt.timedelta(days=5)).isoformat()
        db.execute("INSERT INTO domains(domain,score,seen,expires) VALUES('a.com',1,1,?)", (exp,))

        def boom(*a):
            raise OSError
        with self.assertRaises(OSError):
            w.send_alerts(db, cfg, boom)
        self.assertEqual(w.send_alerts(db, cfg, lambda *a: None), 1)

    def test_state_send_failure_is_retried(self):
        cfg = configparser.ConfigParser()
        cfg["check"] = {"thresholds": "30"}
        db, sent = w.open_db(":memory:"), []
        db.execute("INSERT INTO domains(domain,score,seen,status) VALUES('a.com',1,1,'available')")

        def boom(*a):
            raise OSError
        with self.assertRaises(OSError):
            w.send_alerts(db, cfg, boom)
        w.send_alerts(db, cfg, lambda c, title, *a: sent.append(title))
        w.send_alerts(db, cfg, lambda c, title, *a: sent.append(title))
        self.assertEqual(len(sent), 1)

    def fake(self, answers):
        class R:
            def lookup_many(self, domains):
                for d in domains:
                    yield (d,) + answers.get(d, ((True, "2030-01-01T00:00:00+00:00", ["active"]), None))
        return R()

    def seeded(self, statuses):
        db = w.open_db(":memory:")
        for i, s in enumerate(statuses):
            db.execute("INSERT INTO domains(domain,score,seen,status) VALUES(?,1,1,?)", (f"d{i}.com", s))
        return db, [f"d{i}.com" for i in range(len(statuses))]

    def statuses(self, db):
        return [r[0] for r in db.execute("SELECT status FROM domains ORDER BY domain")]

    def test_mass_outage_is_held(self):
        gone = ((False, None, []), None)
        db, ds = self.seeded(["active"] * 4)
        errors, held = w.check(db, self.fake({d: gone for d in ds[:3]}), ds, 0)
        self.assertEqual(sorted(held), ds[:3])
        self.assertNotIn("available", self.statuses(db))
        self.assertEqual(db.execute("SELECT count(*) FROM domains WHERE error_since IS NOT NULL").fetchone()[0], 3)
        # tek domain veya silinme asamasindakiler gercek kabul edilir
        db, ds = self.seeded(["active"] * 4)
        self.assertEqual(w.check(db, self.fake({ds[0]: gone}), ds, 0), (0, []))
        self.assertEqual(self.statuses(db).count("available"), 1)
        db, ds = self.seeded(["pending delete"] * 5)
        self.assertEqual(w.check(db, self.fake({d: gone for d in ds}), ds, 0), (0, []))
        self.assertEqual(self.statuses(db).count("available"), 5)

    def test_stuck_errors_reported_once(self):
        cfg, sent = configparser.ConfigParser(), []
        send = lambda c, title, *a: sent.append(title)
        db, ds = self.seeded(["active"] * 2)
        bad = self.fake({ds[0]: (None, "timeout")})
        w.check(db, bad, ds, 0)
        self.assertEqual(w.report_stuck(db, cfg, send), 0)          # henuz 3 gun olmadi
        db.execute("UPDATE domains SET error_since='2020-01-01' WHERE error IS NOT NULL")
        w.check(db, bad, ds, 0)                                     # ilk hata tarihi korunur
        self.assertEqual(w.report_stuck(db, cfg, send), 1)
        self.assertEqual(w.report_stuck(db, cfg, send), 0)
        w.check(db, self.fake({}), ds, 0)                           # duzeldi -> sifirlanir
        self.assertEqual(tuple(db.execute("SELECT error_since, error_alerted FROM domains WHERE domain=?",
                                          (ds[0],)).fetchone()), (None, 0))

    def test_heartbeat_monthly_once(self):
        cfg, sent = configparser.ConfigParser(), []
        db, _ = self.seeded(["active"])
        for _ in range(2):
            w.heartbeat(db, cfg, lambda c, title, *a: sent.append(title))
        self.assertEqual(len(sent), 1)


if __name__ == "__main__":
    unittest.main()
