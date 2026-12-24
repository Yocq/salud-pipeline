"""Ejecutar: python3 -m unittest discover -s receptor/tests"""
import json
import os
import sys
import tempfile
import unittest
from pathlib import Path

os.environ["LOCAL_TZ"] = "America/Santiago"
sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "app"))
import receiver as r  # noqa: E402


def at(hhmm):
    return f"2026-12-15T{hhmm}:00-03:00"


def sleep(end, seconds):
    return {"session_end_time": at(end), "duration_seconds": seconds, "stages": [], "metadata": {"id": "s1"}}


def steps(count, end):
    return {"count": count, "start_time": at("00:00"), "end_time": at(end)}


class ReceiverTest(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        r.DB_PATH = os.path.join(tmp.name, "h.db")
        self.conn = r.connect()
        self.addCleanup(self.conn.close)
        self.conn.executescript(r.SCHEMA)
        r.migrate(self.conn)

    def send(self, **arrays):
        return r.ingest(json.dumps({"timestamp": "t", **arrays}).encode())

    def q(self, sql):
        return self.conn.execute(sql).fetchall()

    def test_total_diario_que_crece_se_reemplaza(self):
        self.send(steps=[steps(600, "09:00")])
        self.send(steps=[steps(900, "10:00")])
        self.assertEqual(self.q("SELECT steps FROM v_steps_daily"), [(900,)])

    def test_sueno_editado_se_reemplaza(self):
        self.send(sleep=[sleep("07:00", 21600)])
        self.send(sleep=[sleep("08:00", 25200)])
        self.assertEqual(self.q("SELECT hours FROM v_sleep"), [(7.0,)])

    def test_muestras_con_el_mismo_id_se_conservan(self):
        hr = [{"bpm": 60 + i, "time": at(f"01:0{i}"), "metadata": {"id": "h1"}} for i in range(5)]
        self.send(heart_rate=hr)
        self.send(heart_rate=hr)
        self.assertEqual(self.q("SELECT COUNT(*) FROM v_heart_rate"), [(5,)])

    def test_borrado_y_reenvio(self):
        self.send(sleep=[sleep("07:00", 21600)])
        self.assertEqual(self.send(deleted=[{"type": "sleep", "id": "s1"}])["deleted"], 1)
        self.assertEqual(self.q("SELECT COUNT(*) FROM v_sleep"), [(0,)])
        self.send(sleep=[sleep("07:00", 21600)])
        self.assertEqual(self.q("SELECT COUNT(*) FROM v_sleep"), [(1,)])

    def test_migrar_reconstruye_desde_payloads(self):
        self.send(steps=[steps(600, "09:00")], sleep=[sleep("07:00", 21600)])
        self.send(steps=[steps(900, "10:00")])
        self.send(deleted=[{"type": "sleep", "id": "s1"}])
        cols = "type,hc_id,start_utc,end_utc,deleted_at,first_seen,last_seen,payload_id,data"
        expected = self.q(f"SELECT {cols} FROM records ORDER BY type")
        with self.conn:  # simula una base con las claves antiguas y una fila duplicada
            self.conn.execute("UPDATE records SET uid='old-'||type")
            self.conn.execute("INSERT INTO records (uid,type,first_seen,last_seen,data) VALUES ('dup','steps','','','{}')")
            self.conn.execute("PRAGMA user_version=0")
        r.migrate(self.conn)
        self.assertEqual(self.q(f"SELECT {cols} FROM records ORDER BY type"), expected)


if __name__ == "__main__":
    unittest.main()
