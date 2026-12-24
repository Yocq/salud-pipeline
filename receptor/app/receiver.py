"""Receptor de health-connect-webhook (HC Webhook) -> SQLite.

Sin dependencias externas: solo biblioteca estándar de Python.

Endpoints:
  POST /webhook  -> recibe el JSON de HC Webhook (requiere cabecera X-API-Key)
  GET  /health   -> estado del servicio (sin datos de salud)

Diseño:
  - payloads: cada POST se guarda íntegro (auditoría y re-procesado si cambia el esquema).
  - records : un registro por objeto de cada array, con campos comunes extraídos
              (tipo, origen, tiempos) y el objeto completo en JSON. Upsert idempotente.
  - vistas  : v_* por tipo de dato, con json_extract, para consultar sin conocer el JSON.
"""
import gzip
import hashlib
import hmac
import json
import logging
import os
import sqlite3
import threading
from datetime import datetime, timedelta, timezone
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer

try:
    from zoneinfo import ZoneInfo
except ImportError:  # pragma: no cover
    ZoneInfo = None

DB_PATH = os.environ.get("DB_PATH", "/data/health.db")
API_KEY = os.environ.get("API_KEY", "")
PORT = int(os.environ.get("PORT", "8080"))
LOCAL_TZ_NAME = os.environ.get("LOCAL_TZ", "America/Santiago")
MAX_BODY = int(os.environ.get("MAX_BODY_MB", "64")) * 1024 * 1024

logging.basicConfig(level=logging.INFO, format="%(asctime)s %(levelname)s %(message)s")
log = logging.getLogger("receptor")

try:
    LOCAL_TZ = ZoneInfo(LOCAL_TZ_NAME) if ZoneInfo else None
except Exception:
    LOCAL_TZ = None
    log.warning("Zona horaria %s no disponible; se usará el offset del propio dato", LOCAL_TZ_NAME)

# Claves del JSON raíz que no son arrays de registros.
ROOT_META_KEYS = {"timestamp", "app_version", "timezone", "deleted"}

# Tipos en que un registro llega como varias muestras que comparten metadata.id.
SERIES_TYPES = {"heart_rate", "skin_temperature"}
# Súbelo si cambia make_uid: al arrancar, records se reconstruye desde payloads.
UID_VERSION = 1

SCHEMA = """
PRAGMA journal_mode=WAL;
CREATE TABLE IF NOT EXISTS payloads (
    id           INTEGER PRIMARY KEY AUTOINCREMENT,
    received_at  TEXT NOT NULL,
    payload_ts   TEXT,
    app_version  TEXT,
    timezone     TEXT,
    n_records    INTEGER,
    body_gz      BLOB NOT NULL
);
CREATE TABLE IF NOT EXISTS records (
    uid               TEXT PRIMARY KEY,   -- clave de idempotencia (ver make_uid)
    type              TEXT NOT NULL,      -- clave del payload: steps, nutrition, sleep...
    hc_id             TEXT,               -- metadata.id de Health Connect
    data_origin       TEXT,               -- paquete que escribió el dato
    recording_method  TEXT,
    is_aggregate      INTEGER NOT NULL DEFAULT 0,
    start_utc         TEXT,               -- ISO-8601 UTC
    end_utc           TEXT,
    local_date        TEXT,               -- YYYY-MM-DD en LOCAL_TZ (inicio; sueño: fin)
    last_modified     TEXT,
    deleted_at        TEXT,               -- no NULL si HC informó que se borró
    first_seen        TEXT NOT NULL,
    last_seen         TEXT NOT NULL,
    payload_id        INTEGER REFERENCES payloads(id),
    data              TEXT NOT NULL       -- objeto JSON completo tal como llegó
);
CREATE INDEX IF NOT EXISTS ix_records_type_date ON records(type, local_date);
CREATE INDEX IF NOT EXISTS ix_records_hcid ON records(hc_id);
CREATE INDEX IF NOT EXISTS ix_records_origin ON records(data_origin);

-- Qué app escribe qué tipo de dato: sirve para decidir el filtro por origen.
CREATE VIEW IF NOT EXISTS v_sources AS
SELECT type, COALESCE(data_origin, '(agregado sin origen)') AS data_origin,
       COUNT(*) AS n, MIN(local_date) AS desde, MAX(local_date) AS hasta
FROM records WHERE deleted_at IS NULL
GROUP BY type, data_origin;

CREATE VIEW IF NOT EXISTS v_steps AS
SELECT local_date, data_origin, start_utc, end_utc,
       json_extract(data,'$.count') AS steps
FROM records WHERE type='steps' AND deleted_at IS NULL;

CREATE VIEW IF NOT EXISTS v_steps_daily AS
SELECT local_date, data_origin, SUM(steps) AS steps
FROM v_steps GROUP BY local_date, data_origin;

CREATE VIEW IF NOT EXISTS v_nutrition AS
SELECT local_date, data_origin, start_utc,
       json_extract(data,'$.meal_type')            AS meal_type,
       json_extract(data,'$.name')                 AS name,
       json_extract(data,'$.calories')             AS kcal,
       json_extract(data,'$.protein_grams')        AS protein_g,
       json_extract(data,'$.carbs_grams')          AS carbs_g,
       json_extract(data,'$.fat_grams')            AS fat_g,
       json_extract(data,'$.sugar_grams')          AS sugar_g,
       json_extract(data,'$.dietary_fiber_grams')  AS fiber_g,
       json_extract(data,'$.sodium_grams')         AS sodium_g
FROM records WHERE type='nutrition' AND deleted_at IS NULL;

CREATE VIEW IF NOT EXISTS v_nutrition_daily AS
SELECT local_date, data_origin, COUNT(*) AS items,
       ROUND(SUM(kcal),1) AS kcal, ROUND(SUM(protein_g),1) AS protein_g,
       ROUND(SUM(carbs_g),1) AS carbs_g, ROUND(SUM(fat_g),1) AS fat_g,
       ROUND(SUM(fiber_g),1) AS fiber_g
FROM v_nutrition GROUP BY local_date, data_origin;

CREATE VIEW IF NOT EXISTS v_sleep AS
SELECT local_date, data_origin, start_utc, end_utc,
       ROUND(json_extract(data,'$.duration_seconds')/3600.0, 2) AS hours,
       json_extract(data,'$.stages') AS stages_json
FROM records WHERE type='sleep' AND deleted_at IS NULL;

CREATE VIEW IF NOT EXISTS v_sleep_stages AS
SELECT r.local_date, r.data_origin,
       json_extract(s.value,'$.stage')            AS stage,
       json_extract(s.value,'$.start_time')       AS start_time,
       json_extract(s.value,'$.duration_seconds') AS seconds
FROM records r, json_each(r.data,'$.stages') s
WHERE r.type='sleep' AND r.deleted_at IS NULL;

CREATE VIEW IF NOT EXISTS v_heart_rate AS
SELECT local_date, data_origin, start_utc AS time_utc, is_aggregate,
       COALESCE(json_extract(data,'$.avg'), json_extract(data,'$.bpm')) AS bpm,
       json_extract(data,'$.min') AS bpm_min, json_extract(data,'$.max') AS bpm_max
FROM records WHERE type='heart_rate' AND deleted_at IS NULL;

CREATE VIEW IF NOT EXISTS v_resting_heart_rate AS
SELECT local_date, data_origin, start_utc AS time_utc, json_extract(data,'$.bpm') AS bpm
FROM records WHERE type='resting_heart_rate' AND deleted_at IS NULL;

CREATE VIEW IF NOT EXISTS v_oxygen_saturation AS
SELECT local_date, data_origin, start_utc AS time_utc,
       COALESCE(json_extract(data,'$.avg'), json_extract(data,'$.percentage')) AS spo2
FROM records WHERE type='oxygen_saturation' AND deleted_at IS NULL;

CREATE VIEW IF NOT EXISTS v_exercise AS
SELECT local_date, data_origin, start_utc, end_utc,
       json_extract(data,'$.type')               AS exercise_type,
       ROUND(json_extract(data,'$.duration_seconds')/60.0,1) AS minutes,
       json_extract(data,'$.distance_meters')    AS distance_m,
       json_extract(data,'$.steps')              AS steps,
       json_extract(data,'$.avg_heart_rate_bpm') AS avg_hr,
       json_extract(data,'$.max_heart_rate_bpm') AS max_hr
FROM records WHERE type='exercise' AND deleted_at IS NULL;

CREATE VIEW IF NOT EXISTS v_calories AS
SELECT local_date, data_origin, type, start_utc, end_utc,
       json_extract(data,'$.calories') AS kcal
FROM records WHERE type IN ('active_calories','total_calories') AND deleted_at IS NULL;

CREATE VIEW IF NOT EXISTS v_weight AS
SELECT local_date, data_origin, start_utc AS time_utc, json_extract(data,'$.kilograms') AS kg
FROM records WHERE type='weight' AND deleted_at IS NULL;
"""

_write_lock = threading.Lock()


def connect():
    conn = sqlite3.connect(DB_PATH, timeout=30)
    conn.execute("PRAGMA busy_timeout=30000")
    conn.execute("PRAGMA foreign_keys=ON")
    return conn


def parse_ts(value):
    """ISO-8601 (con Z u offset) -> datetime con zona. None si no se puede."""
    if not isinstance(value, str) or not value:
        return None
    try:
        dt = datetime.fromisoformat(value.replace("Z", "+00:00"))
    except ValueError:
        return None
    if dt.tzinfo is None:  # no debería ocurrir; se asume UTC
        dt = dt.replace(tzinfo=timezone.utc)
    return dt


def to_utc_iso(dt):
    return dt.astimezone(timezone.utc).strftime("%Y-%m-%dT%H:%M:%S.%f")[:-3] + "Z" if dt else None


def local_date_of(dt):
    if dt is None:
        return None
    return (dt.astimezone(LOCAL_TZ) if LOCAL_TZ else dt).date().isoformat()


def record_times(rec):
    """Devuelve (inicio, fin) como datetime, según la forma del registro."""
    start = parse_ts(rec.get("start_time") or rec.get("time"))
    end = parse_ts(rec.get("end_time") or rec.get("session_end_time"))
    if start is None and end is not None and isinstance(rec.get("duration_seconds"), (int, float)):
        start = end - timedelta(seconds=rec["duration_seconds"])  # sleep solo trae el fin
    return start, end


def is_aggregate(rec):
    return "avg" in rec or "avg_delta_celsius" in rec


def make_uid(rtype, rec, start, end, meta):
    """Clave estable para que reenvíos y ediciones hagan upsert, no duplicados.

    - Agregados por bucket (FC, SpO2... en modo N minutos): la doc pide upsert por
      tipo + inicio de bucket. Su metadata es la de la primera muestra, que puede
      cambiar en un reenvío, así que no se usa.
    - Muestras de serie (SERIES_TYPES, p. ej. FC en resolución Full): metadata.id + instante,
      porque varias muestras comparten el mismo metadata.id.
    - Resto de registros crudos: solo metadata.id, para que editar la hora de un sueño o
      ejercicio reemplace la fila.
    - Sin metadata (pasos/distancia/calorías agregados por bucket o día): tipo + inicio. El
      fin no se usa: el total de hoy llega con un end_time mayor en cada sincronización.
    """
    t0 = to_utc_iso(start) or ""
    if is_aggregate(rec):
        basis = f"agg|{rtype}|{t0}"
    elif meta.get("id"):
        basis = f"id|{rtype}|{meta['id']}"
        if rtype in SERIES_TYPES:
            basis += f"|{t0}"
    else:
        basis = f"noid|{rtype}|{t0}|{meta.get('data_origin') or ''}"
    return hashlib.sha256(basis.encode()).hexdigest()[:32]


UPSERT = """
INSERT INTO records (uid, type, hc_id, data_origin, recording_method, is_aggregate,
                     start_utc, end_utc, local_date, last_modified, deleted_at,
                     first_seen, last_seen, payload_id, data)
VALUES (?,?,?,?,?,?,?,?,?,?,NULL,?,?,?,?)
ON CONFLICT(uid) DO UPDATE SET
    hc_id=excluded.hc_id, data_origin=excluded.data_origin,
    recording_method=excluded.recording_method, is_aggregate=excluded.is_aggregate,
    start_utc=excluded.start_utc, end_utc=excluded.end_utc, local_date=excluded.local_date,
    last_modified=excluded.last_modified, deleted_at=NULL,
    last_seen=excluded.last_seen, payload_id=excluded.payload_id, data=excluded.data
"""


def extract(payload, now):
    """Payload -> (filas para UPSERT sin payload_id, borrados)."""
    if not isinstance(payload, dict):
        raise ValueError("el JSON raíz no es un objeto")
    rows = []
    for rtype, items in payload.items():
        if rtype in ROOT_META_KEYS or not isinstance(items, list):
            continue
        for rec in items:
            if not isinstance(rec, dict):
                continue
            meta = rec.get("metadata") or {}
            start, end = record_times(rec)
            rows.append((
                make_uid(rtype, rec, start, end, meta), rtype, meta.get("id"),
                meta.get("data_origin"), meta.get("recording_method"),
                1 if is_aggregate(rec) else 0,
                to_utc_iso(start), to_utc_iso(end),
                # El sueño se asigna al día en que despiertas (fin); el resto, al inicio.
                local_date_of(end if rtype == "sleep" else (start or end)),
                meta.get("last_modified_time"), now, now,
                json.dumps(rec, ensure_ascii=False, separators=(",", ":")),
            ))

    deleted = [d for d in payload.get("deleted") or [] if isinstance(d, dict) and d.get("id")]
    return rows, deleted


def store(conn, rows, deleted, pid, now):
    """Aplica las filas y borrados de un payload. Devuelve cuántas filas marcó como borradas."""
    conn.executemany(UPSERT, [r[:-1] + (pid, r[-1]) for r in rows])
    n_del = 0
    for d in deleted:
        n_del += conn.execute(
            "UPDATE records SET deleted_at=? WHERE hc_id=? AND type=? AND deleted_at IS NULL",
            (now, d["id"], d.get("type")),
        ).rowcount
    return n_del


def migrate(conn):
    """Si cambió make_uid, reconstruye records reprocesando los payloads crudos en orden."""
    if conn.execute("PRAGMA user_version").fetchone()[0] >= UID_VERSION:
        return
    with conn:  # todo o nada
        conn.execute("DELETE FROM records")
        ids = [r[0] for r in conn.execute("SELECT id FROM payloads ORDER BY id")]
        for pid in ids:
            received, body = conn.execute(
                "SELECT received_at, body_gz FROM payloads WHERE id=?", (pid,)).fetchone()
            rows, deleted = extract(json.loads(gzip.decompress(body)), received)
            store(conn, rows, deleted, pid, received)
        conn.execute(f"PRAGMA user_version={UID_VERSION}")
    if ids:
        log.info("records reconstruida desde %s payloads", len(ids))


def ingest(body: bytes):
    payload = json.loads(body)
    now = datetime.now(timezone.utc).strftime("%Y-%m-%dT%H:%M:%S.%f")[:-3] + "Z"
    rows, deleted = extract(payload, now)

    with _write_lock:
        conn = connect()
        try:
            with conn:  # una transacción por payload: todo o nada
                cur = conn.execute(
                    "INSERT INTO payloads (received_at,payload_ts,app_version,timezone,n_records,body_gz)"
                    " VALUES (?,?,?,?,?,?)",
                    (now, payload.get("timestamp"), payload.get("app_version"),
                     payload.get("timezone"), len(rows), gzip.compress(body)),
                )
                pid = cur.lastrowid
                n_del = store(conn, rows, deleted, pid, now)
        finally:
            conn.close()
    return {"ok": True, "payload_id": pid, "records": len(rows), "deleted": n_del}


class Handler(BaseHTTPRequestHandler):
    server_version = "receptor-salud/1.0"

    def _send(self, code, obj):
        data = json.dumps(obj, ensure_ascii=False).encode()
        self.send_response(code)
        self.send_header("Content-Type", "application/json; charset=utf-8")
        self.send_header("Content-Length", str(len(data)))
        self.end_headers()
        self.wfile.write(data)

    def log_message(self, fmt, *args):  # sin volcar datos, solo línea de acceso
        log.info("%s %s", self.address_string(), fmt % args)

    def do_GET(self):
        if self.path.rstrip("/") == "/health":
            try:
                conn = connect()
                n = conn.execute("SELECT COUNT(*) FROM records").fetchone()[0]
                last = conn.execute("SELECT MAX(received_at) FROM payloads").fetchone()[0]
                conn.close()
                return self._send(200, {"status": "ok", "records": n, "last_payload": last})
            except Exception as e:
                return self._send(500, {"status": "error", "error": str(e)})
        self._send(404, {"error": "not found"})

    def do_POST(self):
        if self.path.rstrip("/") != "/webhook":
            return self._send(404, {"error": "not found"})
        key = self.headers.get("X-API-Key", "")
        if not API_KEY or not hmac.compare_digest(key.encode(), API_KEY.encode()):
            return self._send(401, {"error": "unauthorized"})
        length = int(self.headers.get("Content-Length") or 0)
        if length <= 0 or length > MAX_BODY:
            return self._send(413, {"error": "body vacío o demasiado grande"})
        body = self.rfile.read(length)
        try:
            result = ingest(body)
        except (ValueError, json.JSONDecodeError) as e:
            log.warning("payload inválido: %s", e)
            return self._send(400, {"error": f"payload inválido: {e}"})
        except Exception:
            log.exception("error guardando payload")
            # 5xx => la app reintenta y conserva el payload en su outbox
            return self._send(500, {"error": "error interno"})
        log.info("payload %s: %s registros, %s borrados", result["payload_id"], result["records"], result["deleted"])
        self._send(200, result)


def main():
    if not API_KEY or len(API_KEY) < 24:
        raise SystemExit("API_KEY no definida o demasiado corta (mínimo 24 caracteres)")
    os.makedirs(os.path.dirname(DB_PATH) or ".", exist_ok=True)
    conn = connect()
    conn.executescript(SCHEMA)
    migrate(conn)
    conn.close()
    log.info("Escuchando en :%s, BD %s, zona %s", PORT, DB_PATH, LOCAL_TZ_NAME)
    ThreadingHTTPServer(("0.0.0.0", PORT), Handler).serve_forever()


if __name__ == "__main__":
    main()
