"""Persistência em SQLite (WAL) para amostras e eventos.

Nunca armazena certificado, chave privada, senha ou CNPJ do certificado —
apenas métricas públicas de disponibilidade e latência.
"""
from __future__ import annotations

import logging
import math
import queue
import sqlite3
import threading
import time
from datetime import datetime, timezone
from pathlib import Path

from . import config
from .sefaz_client import Sample

log = logging.getLogger(__name__)

SCHEMA_SQL = """
CREATE TABLE IF NOT EXISTS samples (
    id          INTEGER PRIMARY KEY AUTOINCREMENT,
    documento   TEXT NOT NULL DEFAULT 'NFe',
    target_id   TEXT NOT NULL,
    autorizador TEXT NOT NULL,
    uf          TEXT NOT NULL,
    cuf         INTEGER NOT NULL,
    ambiente    INTEGER NOT NULL,
    papel       TEXT NOT NULL,
    ts          INTEGER NOT NULL,
    timestamp   TEXT NOT NULL,
    status      TEXT NOT NULL,
    latency_ms  REAL,
    connect_ms  REAL,
    tls_ms      REAL,
    ttfb_ms     REAL,
    http_status INTEGER,
    c_stat      TEXT,
    x_motivo    TEXT,
    t_med       INTEGER,
    dh_recbto   TEXT,
    error       TEXT,
    conn_reused INTEGER
);
CREATE INDEX IF NOT EXISTS ix_samples_target_ts ON samples(target_id, ts);
CREATE INDEX IF NOT EXISTS ix_samples_ts ON samples(ts);

CREATE TABLE IF NOT EXISTS events (
    id         INTEGER PRIMARY KEY AUTOINCREMENT,
    ts         INTEGER NOT NULL,
    timestamp  TEXT NOT NULL,
    scope      TEXT NOT NULL,
    ref        TEXT NOT NULL,
    from_state TEXT,
    to_state   TEXT NOT NULL,
    detail     TEXT
);
CREATE INDEX IF NOT EXISTS ix_events_ts ON events(ts);
"""

WINDOW_SECONDS: dict[str, int] = {
    "1h": 3600,
    "6h": 6 * 3600,
    "24h": 24 * 3600,
    "7d": 7 * 86400,
    "30d": 30 * 86400,
}

# Buckets em ms para downsample automático nas janelas longas
WINDOW_BUCKET_MS: dict[str, int | None] = {
    "1h": None,
    "6h": None,
    "24h": 5 * 60 * 1000,
    "7d": 30 * 60 * 1000,
    "30d": 2 * 3600 * 1000,
}


def _percentile(values: list[float], p: float) -> float | None:
    if not values:
        return None
    s = sorted(values)
    idx = min(len(s) - 1, max(0, math.ceil((p / 100.0) * len(s)) - 1))
    return round(s[idx], 1)


class Storage:
    def __init__(self, db_path: Path | str | None = None) -> None:
        self.db_path = Path(db_path) if db_path is not None else config.DB_PATH
        self.db_path.parent.mkdir(parents=True, exist_ok=True)
        self._queue: queue.Queue[tuple[str, tuple]] = queue.Queue()
        self._stop = threading.Event()
        self._writer: threading.Thread | None = None
        self._last_prune = 0.0
        self._init_db()

    def _connect(self) -> sqlite3.Connection:
        conn = sqlite3.connect(str(self.db_path), timeout=30.0)
        conn.row_factory = sqlite3.Row
        conn.execute("PRAGMA journal_mode=WAL")
        conn.execute("PRAGMA synchronous=NORMAL")
        return conn

    def _init_db(self) -> None:
        conn = self._connect()
        try:
            conn.executescript(SCHEMA_SQL)
            # Migração automática para bancos criados antes do suporte multi-documento
            cols = {r["name"] for r in conn.execute("PRAGMA table_info(samples)").fetchall()}
            if "documento" not in cols:
                conn.execute("ALTER TABLE samples ADD COLUMN documento TEXT NOT NULL DEFAULT 'NFe'")
            if "conn_reused" not in cols:
                conn.execute("ALTER TABLE samples ADD COLUMN conn_reused INTEGER")
            # Versões antigas gravavam o titular do certificado (razão social:CNPJ) no
            # detalhe do evento, que é público. Remove esses dados (idempotente).
            conn.execute(
                "UPDATE events SET detail = CASE to_state "
                "WHEN 'loaded' THEN 'Certificado carregado' "
                "WHEN 'removed' THEN 'Certificado removido' ELSE '' END "
                "WHERE scope = 'system' AND ref = 'certificate' "
                "AND detail NOT IN ('Certificado carregado', 'Certificado removido', '')"
            )
            conn.commit()
        finally:
            conn.close()

    def start(self) -> None:
        if self._writer and self._writer.is_alive():
            return
        self._stop.clear()
        self._writer = threading.Thread(target=self._writer_loop, name="sqlite-writer", daemon=True)
        self._writer.start()

    def stop(self) -> None:
        self._stop.set()
        if self._writer and self._writer.is_alive():
            self._writer.join(timeout=5.0)

    def flush(self, timeout: float = 5.0) -> None:
        deadline = time.monotonic() + timeout
        while not self._queue.empty() and time.monotonic() < deadline:
            time.sleep(0.02)

    def queue_size(self) -> int:
        return self._queue.qsize()

    def db_size_bytes(self) -> int:
        try:
            return self.db_path.stat().st_size
        except OSError:
            return 0

    def enqueue_sample(self, s: Sample) -> None:
        row = (
            s.documento, s.target_id, s.autorizador, s.uf, s.cuf, s.ambiente, s.papel,
            s.ts, s.timestamp, s.status, s.latency_ms, s.connect_ms, s.tls_ms,
            s.ttfb_ms, s.http_status, s.c_stat, s.x_motivo, s.t_med,
            s.dh_recbto, s.error,
            None if s.conn_reused is None else int(s.conn_reused),
        )
        self._queue.put(("sample", row))

    def enqueue_event(self, scope: str, ref: str, from_state: str | None, to_state: str, detail: str = "") -> None:
        now = datetime.now(timezone.utc)
        row = (int(now.timestamp() * 1000), now.isoformat(), scope, ref, from_state, to_state, detail)
        self._queue.put(("event", row))

    def _writer_loop(self) -> None:
        conn = self._connect()
        try:
            while not self._stop.is_set() or not self._queue.empty():
                batch_samples: list[tuple] = []
                batch_events: list[tuple] = []
                deadline = time.monotonic() + 1.0
                while len(batch_samples) + len(batch_events) < 50:
                    remaining = deadline - time.monotonic()
                    if remaining <= 0:
                        break
                    try:
                        kind, row = self._queue.get(timeout=min(0.2, remaining))
                    except queue.Empty:
                        if batch_samples or batch_events or self._stop.is_set():
                            break
                        continue
                    if kind == "sample":
                        batch_samples.append(row)
                    else:
                        batch_events.append(row)

                if batch_samples or batch_events:
                    try:
                        if batch_samples:
                            conn.executemany(
                                """INSERT INTO samples (
                                    documento, target_id, autorizador, uf, cuf, ambiente, papel,
                                    ts, timestamp, status, latency_ms, connect_ms, tls_ms,
                                    ttfb_ms, http_status, c_stat, x_motivo, t_med, dh_recbto, error,
                                    conn_reused
                                ) VALUES (?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?)""",
                                batch_samples,
                            )
                        if batch_events:
                            conn.executemany(
                                """INSERT INTO events (
                                    ts, timestamp, scope, ref, from_state, to_state, detail
                                ) VALUES (?,?,?,?,?,?,?)""",
                                batch_events,
                            )
                        conn.commit()
                    except sqlite3.Error as exc:
                        log.error("Erro ao gravar lote no SQLite: %s", exc)

                now = time.monotonic()
                if now - self._last_prune > 3600:
                    self._last_prune = now
                    self._prune(conn)
        finally:
            conn.close()

    def _prune(self, conn: sqlite3.Connection) -> None:
        cutoff_ms = int((time.time() - config.RETENTION_RAW_DAYS * 86400) * 1000)
        try:
            conn.execute("DELETE FROM samples WHERE ts < ?", (cutoff_ms,))
            conn.execute("DELETE FROM events WHERE ts < ?", (cutoff_ms,))
            conn.commit()
        except sqlite3.Error as exc:
            log.warning("Falha na limpeza de retenção: %s", exc)

    def _row_to_sample_dict(self, r: sqlite3.Row) -> dict:
        d = dict(r)
        if d.get("conn_reused") is not None:
            d["conn_reused"] = bool(d["conn_reused"])
        c, t = d.get("connect_ms"), d.get("tls_ms")
        d["handshake_ms"] = round(c + t, 1) if (c is not None and t is not None) else t
        return d

    def recent_samples(self, target_id: str, limit: int = 50) -> list[dict]:
        conn = self._connect()
        try:
            rows = conn.execute(
                "SELECT * FROM samples WHERE target_id = ? ORDER BY ts DESC LIMIT ?",
                (target_id, limit),
            ).fetchall()
            return [self._row_to_sample_dict(r) for r in reversed(rows)]
        finally:
            conn.close()

    def latest_per_target(self, target_ids: list[str] | None = None, per_target: int = 5) -> dict[str, list[dict]]:
        conn = self._connect()
        try:
            if target_ids:
                placeholders = ",".join("?" for _ in target_ids)
                sql = f"""
                    SELECT * FROM (
                        SELECT *, ROW_NUMBER() OVER (PARTITION BY target_id ORDER BY ts DESC) AS rn
                        FROM samples WHERE target_id IN ({placeholders})
                    ) WHERE rn <= ?
                    ORDER BY target_id, ts ASC
                """
                rows = conn.execute(sql, (*target_ids, per_target)).fetchall()
            else:
                sql = """
                    SELECT * FROM (
                        SELECT *, ROW_NUMBER() OVER (PARTITION BY target_id ORDER BY ts DESC) AS rn
                        FROM samples
                    ) WHERE rn <= ?
                    ORDER BY target_id, ts ASC
                """
                rows = conn.execute(sql, (per_target,)).fetchall()
            out: dict[str, list[dict]] = {}
            for r in rows:
                d = self._row_to_sample_dict(r)
                d.pop("rn", None)
                out.setdefault(d["target_id"], []).append(d)
            return out
        finally:
            conn.close()

    def stats_24h(self, target_ids: list[str] | None = None) -> dict[str, dict]:
        since_ms = int((time.time() - 86400) * 1000)
        conn = self._connect()
        try:
            if target_ids:
                placeholders = ",".join("?" for _ in target_ids)
                rows = conn.execute(
                    f"SELECT target_id, status, latency_ms FROM samples WHERE ts >= ? AND target_id IN ({placeholders})",
                    (since_ms, *target_ids),
                ).fetchall()
            else:
                rows = conn.execute(
                    "SELECT target_id, status, latency_ms FROM samples WHERE ts >= ?",
                    (since_ms,),
                ).fetchall()
        finally:
            conn.close()

        grouped: dict[str, list[tuple[str, float | None]]] = {}
        for r in rows:
            grouped.setdefault(r["target_id"], []).append((r["status"], r["latency_ms"]))

        stats: dict[str, dict] = {}
        for tid, items in grouped.items():
            valid = [s for s, _ in items if s not in ("skipped", "monitor_offline")]
            online = sum(1 for s in valid if s == "online")
            lats = [lat for s, lat in items if s == "online" and lat is not None]
            stats[tid] = {
                "count": len(valid),
                "availability_24h": round((online / len(valid)) * 100.0, 2) if valid else None,
                "avg_24h_ms": round(sum(lats) / len(lats), 1) if lats else None,
                "p95_24h_ms": _percentile(lats, 95),
            }
        return stats

    def series(self, target_id: str, window: str = "24h") -> dict:
        secs = WINDOW_SECONDS.get(window, 86400)
        bucket_ms = WINDOW_BUCKET_MS.get(window)
        since_ms = int((time.time() - secs) * 1000)

        conn = self._connect()
        try:
            rows = conn.execute(
                """SELECT ts, timestamp, status, latency_ms, connect_ms, tls_ms, c_stat, x_motivo, error, conn_reused
                   FROM samples WHERE target_id = ? AND ts >= ? ORDER BY ts ASC""",
                (target_id, since_ms),
            ).fetchall()
        finally:
            conn.close()

        if bucket_ms is None:
            points = []
            for r in rows:
                c, t = r["connect_ms"], r["tls_ms"]
                hs = round(c + t, 1) if (c is not None and t is not None) else t
                points.append({
                    "ts": r["ts"],
                    "timestamp": r["timestamp"],
                    "status": r["status"],
                    "latency_ms": r["latency_ms"],
                    "connect_ms": c,
                    "tls_ms": t,
                    "handshake_ms": hs,
                    "conn_reused": None if r["conn_reused"] is None else bool(r["conn_reused"]),
                    "c_stat": r["c_stat"],
                    "x_motivo": r["x_motivo"],
                    "error": r["error"],
                })
            return {"resolution": "raw", "points": points}

        buckets: dict[int, list[sqlite3.Row]] = {}
        for r in rows:
            b = (r["ts"] // bucket_ms) * bucket_ms
            buckets.setdefault(b, []).append(r)

        points = []
        for b in sorted(buckets):
            items = buckets[b]
            ok_lats = [r["latency_ms"] for r in items if r["status"] == "online" and r["latency_ms"] is not None]
            tls_vals = [r["tls_ms"] for r in items if r["tls_ms"] is not None]
            conn_vals = [r["connect_ms"] for r in items if r["connect_ms"] is not None]
            n_ok = sum(1 for r in items if r["status"] == "online")
            n_err = sum(1 for r in items if r["status"] not in ("online", "svc_inativo", "skipped"))
            status = "online" if n_ok > 0 and n_err == 0 else ("erro" if n_ok == 0 else "instavel")
            avg_lat = round(sum(ok_lats) / len(ok_lats), 1) if ok_lats else None
            avg_tls = round(sum(tls_vals) / len(tls_vals), 1) if tls_vals else None
            avg_conn = round(sum(conn_vals) / len(conn_vals), 1) if conn_vals else None
            hs = round(avg_conn + avg_tls, 1) if (avg_conn is not None and avg_tls is not None) else avg_tls
            points.append({
                "ts": b,
                "timestamp": datetime.fromtimestamp(b / 1000, tz=timezone.utc).isoformat(),
                "status": status,
                "latency_ms": avg_lat,
                "p95_ms": _percentile(ok_lats, 95),
                "connect_ms": avg_conn,
                "tls_ms": avg_tls,
                "handshake_ms": hs,
                "availability": round((n_ok / len(items)) * 100, 1) if items else None,
                "count": len(items),
            })
        return {"resolution": f"{bucket_ms // 60000}m", "points": points}

    def recent_events(self, ref: str | None = None, limit: int = 50) -> list[dict]:
        conn = self._connect()
        try:
            if ref:
                rows = conn.execute(
                    "SELECT * FROM events WHERE ref = ? ORDER BY ts DESC LIMIT ?",
                    (ref, limit),
                ).fetchall()
            else:
                rows = conn.execute(
                    "SELECT * FROM events ORDER BY ts DESC LIMIT ?",
                    (limit,),
                ).fetchall()
            return [dict(r) for r in rows]
        finally:
            conn.close()

    def export_rows(
        self,
        uf: str | None = None,
        target_id: str | None = None,
        documento: str | None = None,
        days: int = 7,
    ) -> list[dict]:
        days = max(1, min(days, 31))
        since_ms = int((time.time() - days * 86400) * 1000)
        clauses = ["ts >= ?"]
        params: list[object] = [since_ms]
        if target_id:
            clauses.append("target_id = ?")
            params.append(target_id)
        if uf:
            clauses.append("uf = ?")
            params.append(uf.upper())
        if documento:
            clauses.append("documento = ?")
            params.append(documento)
        sql = f"SELECT * FROM samples WHERE {' AND '.join(clauses)} ORDER BY ts ASC"
        conn = self._connect()
        try:
            rows = conn.execute(sql, tuple(params)).fetchall()
            return [self._row_to_sample_dict(r) for r in rows]
        finally:
            conn.close()
