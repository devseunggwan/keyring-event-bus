#!/usr/bin/env python3
"""키링 상태 DB (SQLite) — 여러 모듈이 같은 사실을 공유하고 락을 잡는 단일 저장소.

배경(승관님 2026-12-12): "이게 db를 만들고 너네끼리 상태를 공유하고 락을 만드는 구조가
생겨야 합니다". 기존엔 상태가 JSON 파일 40여 곳에 흩어져 있고, 락 파일도 셋이 서로를
몰랐다(record_dispatch 는 flock, 브리지는 락 없음). 그래서 브리지·디스패처·훅·콘솔이
같은 사실을 각자 다른 파일에 적었고, 결과 유실의 구조적 뿌리가 됐다.

이 모듈은 그 공유 사실을 한 SQLite 파일로 모은다:
  - tasks          : 배분·종료 원장 (record_dispatch 가 쓰고, dispatch_watch·reaper·scan 이 읽는다)
  - results        : 결과 토픽 원장 (publish-result 멱등성 = PRIMARY KEY(partition, offset))
  - discord_requests / questions / threads : 디스코드 요청·결정·스레드 정규화 사본
  - bridge_state   : 브리지의 큰 상태 dict(오프셋·워터마크·sweep 등) 단일 행 — 원자 저장
  - locks          : DB 기반 락(만료되면 뺏을 수 있음)

WAL 모드라 다중 프로세스 동시 읽기 + 단일 쓰기(트랜잭션)가 보장된다. 쓰기는
`BEGIN IMMEDIATE ... COMMIT` 한 트랜잭션으로 한다. PG 로 옮길 때를 대비해 SQL 은 표준
문법만 쓴다(예약어 회피, AUTOINCREMENT 대신 명시 PK).

이 모듈은 `KEYRING_DB_PATH` 로 경로를 바꿀 수 있다(테스트용).
"""
from __future__ import annotations

import json
import os
import sqlite3
import threading
import time
from contextlib import contextmanager
from pathlib import Path

# 연결이 여러 스레드에서 공유되므로(check_same_thread=False) 쓰기 트랜잭션을 프로세스
# 전역 락으로 직렬화한다. BEGIN IMMEDIATE 경합으로 인한 "cannot start a transaction
# within a transaction" / "database is locked" 를 막는다. 읽기는 WAL 스냅샷이라 락 불필요.
_WRITE_LOCK = threading.RLock()


def _bus_root() -> str:
    env = os.environ.get("KEYRING_BUS_ROOT")
    if env:
        return os.path.abspath(os.path.expanduser(env))
    return str(Path(__file__).resolve().parent.parent)


ROOT = _bus_root()
DEFAULT_DB_PATH = os.environ.get("KEYRING_DB_PATH") or os.path.join(ROOT, "state", "keyring.db")

SCHEMA_VERSION = 1


def db_path() -> str:
    return os.environ.get("KEYRING_DB_PATH") or DEFAULT_DB_PATH


# ---------------------------------------------------------------- connection
def connect(path: str | None = None) -> sqlite3.Connection:
    """WAL·busy_timeout·foreign_keys 를 건 연결을 연다(행은 dict 로)."""
    p = path or db_path()
    os.makedirs(os.path.dirname(p), exist_ok=True)
    # check_same_thread=False: 브리지는 디스코드 게이트웨이·워커 등 여러 스레드에서 같은
    # 연결을 쓴다. sqlite3 기본값(True)은 생성 스레드 밖에서 쓰면 ProgrammingError 를 던진다.
    # 동시 쓰기는 write_tx(BEGIN IMMEDIATE)가 직렬화하고, 읽기는 WAL 로 스냅샷 일관성을
    # 가지므로 스레드 간 공유가 안전하다.
    conn = sqlite3.connect(p, timeout=5.0, isolation_level=None,
                           check_same_thread=False)  # autocommit; 트랜잭션은 직접
    conn.row_factory = sqlite3.Row
    conn.execute("PRAGMA journal_mode=WAL")
    conn.execute("PRAGMA busy_timeout=5000")
    conn.execute("PRAGMA foreign_keys=ON")
    conn.execute("PRAGMA synchronous=NORMAL")
    return conn


SCHEMA = """
CREATE TABLE IF NOT EXISTS schema_version (
    version INTEGER NOT NULL
);

CREATE TABLE IF NOT EXISTS tasks (
    task_id        TEXT PRIMARY KEY,
    chat_id        TEXT,
    lane           TEXT,
    title          TEXT,
    goal           TEXT,
    status         TEXT,
    dispatched_at  TEXT,
    closed_at      TEXT,
    closed_reason  TEXT,
    source         TEXT
);
CREATE INDEX IF NOT EXISTS idx_tasks_chat ON tasks(chat_id);
CREATE INDEX IF NOT EXISTS idx_tasks_status ON tasks(status);

CREATE TABLE IF NOT EXISTS results (
    task_id              TEXT NOT NULL,
    partition            TEXT NOT NULL,
    "offset"             INTEGER NOT NULL,
    status               TEXT,
    summary              TEXT,
    detail               TEXT,
    received_at          TEXT,
    delivered_channel    TEXT,
    delivered_message_id TEXT,
    PRIMARY KEY (partition, "offset")
);
CREATE UNIQUE INDEX IF NOT EXISTS uq_results_task ON results(task_id, partition, "offset");
CREATE INDEX IF NOT EXISTS idx_results_task ON results(task_id);

CREATE TABLE IF NOT EXISTS discord_requests (
    task_id     TEXT PRIMARY KEY,
    channel_id  TEXT,
    message_id  TEXT,
    title       TEXT,
    created_at  INTEGER,
    ack_msg_id  TEXT
);

CREATE TABLE IF NOT EXISTS questions (
    request_id   TEXT PRIMARY KEY,
    task_id      TEXT,
    thread_id    TEXT,
    parent_id    TEXT,
    title        TEXT,
    options_json TEXT,
    state        TEXT,
    created_at   INTEGER,
    answered_at  INTEGER,
    cleaned      INTEGER DEFAULT 0
);

CREATE TABLE IF NOT EXISTS threads (
    thread_id  TEXT PRIMARY KEY,
    parent_id  TEXT,
    task_id    TEXT,
    kind       TEXT,
    created_at INTEGER,
    archived   INTEGER DEFAULT 0
);

CREATE TABLE IF NOT EXISTS bridge_state (
    name       TEXT PRIMARY KEY,
    json       TEXT NOT NULL,
    updated_at INTEGER
);

CREATE TABLE IF NOT EXISTS locks (
    name        TEXT PRIMARY KEY,
    owner       TEXT,
    acquired_at REAL,
    expires_at  REAL
);

-- 모든 소비자가 자기 오프셋을 여기서 읽고 쓴다(JSON 오프셋 파일 폐기 대상).
CREATE TABLE IF NOT EXISTS consumer_offsets (
    consumer   TEXT NOT NULL,
    topic      TEXT NOT NULL,
    partition  TEXT NOT NULL,
    "offset"   INTEGER NOT NULL,
    updated_at INTEGER,
    PRIMARY KEY(consumer, topic, partition)
);

-- 디스코드 전달을 트랜잭션 안에서 outbox 에 적고 별도 워커가 꺼내 보내는 표준 패턴.
-- DB 커밋과 외부 전송 사이의 유실을 없앤다.
CREATE TABLE IF NOT EXISTS outbox (
    id           INTEGER PRIMARY KEY AUTOINCREMENT,
    kind         TEXT NOT NULL,
    payload_json TEXT NOT NULL,
    created_at   INTEGER,
    sent_at      INTEGER,
    attempts     INTEGER DEFAULT 0,
    last_error   TEXT
);
CREATE INDEX IF NOT EXISTS idx_outbox_unsent ON outbox(sent_at);
"""


def init_db(conn: sqlite3.Connection | None = None, path: str | None = None) -> sqlite3.Connection:
    """스키마를 생성하고 schema_version 을 맞춘다(멱등)."""
    own = conn is None
    if own:
        conn = connect(path)
    conn.executescript(SCHEMA)
    _ensure_columns(conn)
    row = conn.execute("SELECT version FROM schema_version").fetchone()
    if row is None:
        conn.execute("INSERT INTO schema_version(version) VALUES (?)", (SCHEMA_VERSION,))
    elif row["version"] != SCHEMA_VERSION:
        _migrate(conn, int(row["version"]))
    return conn


def _ensure_columns(conn: sqlite3.Connection) -> None:
    """results 테이블에 전달 재시도용 컬럼이 없으면 더한다(기존 DB 마이그레이션)."""
    cols = {r["name"] for r in conn.execute("PRAGMA table_info(results)").fetchall()}
    for col, decl in (("delivered_at", "INTEGER"), ("deliver_attempts", "INTEGER DEFAULT 0"),
                      ("last_error", "TEXT"), ("detail", "TEXT")):
        if col not in cols:
            conn.execute(f"ALTER TABLE results ADD COLUMN {col} {decl}")


def _migrate(conn: sqlite3.Connection, from_version: int) -> None:
    """향후 스키마 변경 지점. 지금은 v1 뿐이라 버전만 갱신한다."""
    if from_version < SCHEMA_VERSION:
        conn.execute("UPDATE schema_version SET version=?", (SCHEMA_VERSION,))


@contextmanager
def write_tx(conn: sqlite3.Connection):
    """쓰기 트랜잭션(BEGIN IMMEDIATE). 단일 쓰기 직렬화 + 예외 시 롤백.

    연결이 여러 스레드에서 공유되므로 프로세스 전역 _WRITE_LOCK 으로 한 번에 한
    스레드만 트랜잭션에 들어가게 한다(중첩 BEGIN / database is locked 방지).
    """
    with _WRITE_LOCK:
        conn.execute("BEGIN IMMEDIATE")
        try:
            yield conn
            conn.execute("COMMIT")
        except Exception:
            conn.execute("ROLLBACK")
            raise


# ---------------------------------------------------------------- locks
def acquire_lock(conn: sqlite3.Connection, name: str, owner: str,
                 ttl_secs: float = 60.0) -> bool:
    """DB 락을 잡는다. 이미 살아있는 락이 있으면 False. 만료(expires_at 지남)면 뺏는다.

    파일 flock 대신 이걸 쓴다 — 죽은 프로세스가 락을 영원히 남기지 않는다.
    """
    now = time.time()
    with write_tx(conn):
        row = conn.execute("SELECT owner, expires_at FROM locks WHERE name=?", (name,)).fetchone()
        if row is not None and row["expires_at"] is not None and float(row["expires_at"]) > now:
            return False  # 살아있는 락
        conn.execute(
            "INSERT INTO locks(name, owner, acquired_at, expires_at) VALUES (?,?,?,?) "
            "ON CONFLICT(name) DO UPDATE SET owner=excluded.owner, "
            "acquired_at=excluded.acquired_at, expires_at=excluded.expires_at",
            (name, owner, now, now + ttl_secs))
    return True


def release_lock(conn: sqlite3.Connection, name: str, owner: str | None = None) -> None:
    with write_tx(conn):
        if owner is None:
            conn.execute("DELETE FROM locks WHERE name=?", (name,))
        else:
            conn.execute("DELETE FROM locks WHERE name=? AND owner=?", (name, owner))


@contextmanager
def db_lock(name: str, owner: str, ttl_secs: float = 60.0, conn: sqlite3.Connection | None = None):
    """DB 락 컨텍스트. 못 잡으면 BlockingError 대신 False 를 내지 않고 예외 대신 None-yield.

    간단히: 잡히면 yield True, 못 잡으면 yield False(호출부가 분기).
    """
    own = conn is None
    c = conn or connect()
    try:
        ok = acquire_lock(c, name, owner, ttl_secs)
        yield ok
        if ok:
            release_lock(c, name, owner)
    finally:
        if own:
            c.close()


# ---------------------------------------------------------------- tasks
def upsert_task(conn: sqlite3.Connection, rec: dict) -> None:
    """tasks 한 행을 upsert(부분 레코드도 허용 — 있는 필드만 덮는다).

    status 는 '마지막 비어있지 않은 값'이 이긴다(dispatched.jsonl 병합 규칙과 동일):
    뒤에 status 없는 줄이 와도 이전 status 를 지우지 않는다.
    """
    tid = rec.get("task_id")
    if not tid:
        return
    cols = ["task_id", "chat_id", "lane", "title", "goal", "status",
            "dispatched_at", "closed_at", "closed_reason", "source"]
    vals = [rec.get(c) for c in cols]
    sets = []
    for c in cols:
        if c == "task_id":
            continue
        if c == "status":
            sets.append("status=COALESCE(NULLIF(excluded.status,''), tasks.status)")
        else:
            sets.append(f"{c}=COALESCE(excluded.{c}, tasks.{c})")
    with write_tx(conn):
        conn.execute(
            "INSERT INTO tasks(" + ",".join(cols) + ") VALUES (" +
            ",".join("?" for _ in cols) + ") "
            "ON CONFLICT(task_id) DO UPDATE SET " + ",".join(sets),
            vals)


def get_task(conn: sqlite3.Connection, task_id: str) -> dict | None:
    row = conn.execute("SELECT * FROM tasks WHERE task_id=?", (task_id,)).fetchone()
    return dict(row) if row else None


def all_tasks(conn: sqlite3.Connection) -> list[dict]:
    return [dict(r) for r in conn.execute("SELECT * FROM tasks").fetchall()]


def task_status_map(conn: sqlite3.Connection) -> dict[str, dict]:
    """task_id → 레코드(최신 종료 status 병합용). dispatched.jsonl 대체."""
    return {r["task_id"]: dict(r) for r in conn.execute("SELECT * FROM tasks").fetchall()}


def load_dispatched_merged(conn: sqlite3.Connection) -> dict[str, dict]:
    """tasks 테이블 → task_id → 병합 레코드.

    missing_result_scan.load_dispatched 와 같은 모양을 낸다: 각 레코드에 `_status_seen`
    을 두고, status 는 '마지막 비어있지 않은 값'을 쓴다. status 가 한 번도 없었으면
    `_status_seen=False`.
    """
    merged: dict[str, dict] = {}
    for r in conn.execute("SELECT * FROM tasks").fetchall():
        d = dict(r)
        tid = d.get("task_id")
        if not tid:
            continue
        st = d.get("status")
        d["_status_seen"] = bool(st is not None and str(st).strip() != "")
        merged[tid] = d
    return merged


def dispatched_ids(conn: sqlite3.Connection) -> set[str]:
    """이미 배분된 task_id 집합(tasks 테이블)."""
    return {r[0] for r in conn.execute("SELECT task_id FROM tasks").fetchall()}


# ---------------------------------------------------------------- legacy union helpers
def legacy_jsonl(path: str) -> list[dict]:
    """회전본(.1)·본 파일을 순서대로 읽어 레코드 목록을 낸다(전환 중 합집합 읽기용)."""
    out: list[dict] = []
    for p in (path + ".1", path):
        try:
            with open(p, encoding="utf-8") as f:
                for line in f:
                    line = line.strip()
                    if not line:
                        continue
                    try:
                        out.append(json.loads(line))
                    except Exception:
                        continue
        except FileNotFoundError:
            continue
    return out


def dispatched_merged_with_legacy(conn: sqlite3.Connection, legacy_path: str) -> dict[str, dict]:
    merged: dict[str, dict] = {}
    # legacy 먼저 깔고, DB 로 덮는다(DB 가 최신 정본).
    for r in legacy_jsonl(legacy_path):
        tid = r.get("task_id")
        if not tid:
            continue
        cur = merged.setdefault(tid, {"_status_seen": False})
        for k, v in r.items():
            if k == "status":
                continue
            cur[k] = v
        st = r.get("status")
        if st is not None and str(st).strip() != "":
            cur["status"] = st
            cur["_status_seen"] = True
        cur.setdefault("status", None)
    for tid, d in load_dispatched_merged(conn).items():
        cur = merged.setdefault(tid, {"_status_seen": False})
        for k, v in d.items():
            if k == "_status_seen":
                continue
            if v is not None:
                cur[k] = v
        if d.get("_status_seen"):
            cur["_status_seen"] = True
            cur.setdefault("status", d.get("status"))
    return merged


# ---------------------------------------------------------------- results
def add_result(conn: sqlite3.Connection, task_id: str, partition: str, offset: int,
               status: str | None = None, summary: str | None = None,
               received_at: str | None = None, detail: str | None = None) -> bool:
    """결과 원장에 한 줄 추가. (partition, offset) PK 로 멱등 — 이미 있으면 False.

    `detail` 은 긴 보고 본문이다(#59). 재생 시에도 summary 뒤에 그대로 이어 붙일 수 있게
    원장에 함께 남긴다(토픽 24h 만료 뒤 DB 재생 경로가 상세를 잃지 않게).
    """
    with write_tx(conn):
        try:
            conn.execute(
                'INSERT INTO results(task_id, partition, "offset", status, summary, detail, '
                'received_at) VALUES (?,?,?,?,?,?,?)',
                (task_id, str(partition), int(offset), status, summary, detail, received_at))
            return True
        except sqlite3.IntegrityError:
            return False


def result_exists(conn: sqlite3.Connection, partition: str, offset: int) -> bool:
    row = conn.execute('SELECT 1 FROM results WHERE partition=? AND "offset"=?',
                       (str(partition), int(offset))).fetchone()
    return row is not None


def mark_result_delivered(conn: sqlite3.Connection, partition: str, offset: int,
                          channel: str | None, message_id: str | None) -> None:
    with write_tx(conn):
        conn.execute('UPDATE results SET delivered_channel=?, delivered_message_id=?, '
                     'delivered_at=? WHERE partition=? AND "offset"=?',
                     (channel, message_id, int(time.time()), str(partition), int(offset)))


def record_result_attempt(conn: sqlite3.Connection, partition: str, offset: int,
                          error: str | None = None) -> None:
    """전달 시도 1회를 기록한다(성공 여부와 무관). last_error 가 있으면 갱신."""
    with write_tx(conn):
        conn.execute('UPDATE results SET deliver_attempts=COALESCE(deliver_attempts,0)+1, '
                     'last_error=? WHERE partition=? AND "offset"=?',
                     (error, str(partition), int(offset)))


def undelivered_results(conn: sqlite3.Connection) -> list[dict]:
    """delivered_at 이 없는(=아직 전달 못 한) results 행. 토픽 만료 뒤 재생 소스."""
    rows = conn.execute('SELECT * FROM results WHERE delivered_at IS NULL '
                        'ORDER BY partition, "offset"').fetchall()
    return [dict(r) for r in rows]


# ---------------------------------------------------------------- consumer_offsets
def get_consumer_offset(conn: sqlite3.Connection, consumer: str, topic: str,
                        partition: str) -> int | None:
    row = conn.execute('SELECT "offset" FROM consumer_offsets '
                       'WHERE consumer=? AND topic=? AND partition=?',
                       (consumer, topic, str(partition))).fetchone()
    return int(row["offset"]) if row else None


def load_consumer_offsets(conn: sqlite3.Connection, consumer: str, topic: str) -> dict[str, int]:
    rows = conn.execute('SELECT partition, "offset" FROM consumer_offsets '
                        'WHERE consumer=? AND topic=?', (consumer, topic)).fetchall()
    return {r["partition"]: int(r["offset"]) for r in rows}


def set_consumer_offset(conn: sqlite3.Connection, consumer: str, topic: str,
                        partition: str, offset: int) -> None:
    with write_tx(conn):
        conn.execute('INSERT INTO consumer_offsets(consumer, topic, partition, "offset", updated_at) '
                     'VALUES (?,?,?,?,?) ON CONFLICT(consumer, topic, partition) DO UPDATE SET '
                     '"offset"=excluded."offset", updated_at=excluded.updated_at',
                     (consumer, topic, str(partition), int(offset), int(time.time())))


# ---------------------------------------------------------------- outbox
def outbox_add(conn: sqlite3.Connection, kind: str, payload: dict) -> int:
    with write_tx(conn):
        cur = conn.execute("INSERT INTO outbox(kind, payload_json, created_at, attempts) "
                           "VALUES (?,?,?,0)",
                           (kind, json.dumps(payload, ensure_ascii=False), int(time.time())))
        return int(cur.lastrowid)


def outbox_pending(conn: sqlite3.Connection, limit: int = 50) -> list[dict]:
    rows = conn.execute("SELECT * FROM outbox WHERE sent_at IS NULL ORDER BY id LIMIT ?",
                        (limit,)).fetchall()
    return [dict(r) for r in rows]


def outbox_mark_sent(conn: sqlite3.Connection, oid: int) -> None:
    with write_tx(conn):
        conn.execute("UPDATE outbox SET sent_at=?, attempts=COALESCE(attempts,0)+1 WHERE id=?",
                     (int(time.time()), oid))


def outbox_mark_error(conn: sqlite3.Connection, oid: int, error: str | None) -> None:
    with write_tx(conn):
        conn.execute("UPDATE outbox SET attempts=COALESCE(attempts,0)+1, last_error=? WHERE id=?",
                     (error, oid))


# ---------------------------------------------------------------- bridge_state
def save_bridge_state(conn: sqlite3.Connection, state: dict, name: str = "bridge") -> None:
    """브리지 상태 dict 를 단일 행에 원자적으로 저장(186KB 파일 덮어쓰기 대체)."""
    payload = json.dumps(state, ensure_ascii=False)
    with write_tx(conn):
        conn.execute(
            "INSERT INTO bridge_state(name, json, updated_at) VALUES (?,?,?) "
            "ON CONFLICT(name) DO UPDATE SET json=excluded.json, updated_at=excluded.updated_at",
            (name, payload, int(time.time())))


def load_bridge_state(conn: sqlite3.Connection, name: str = "bridge") -> dict | None:
    row = conn.execute("SELECT json FROM bridge_state WHERE name=?", (name,)).fetchone()
    if row is None:
        return None
    try:
        return json.loads(row["json"])
    except Exception:
        return None


# ---------------------------------------------------------------- entities (mirror)
def upsert_discord_request(conn: sqlite3.Connection, task_id: str, rec: dict) -> None:
    with write_tx(conn):
        conn.execute(
            "INSERT INTO discord_requests(task_id, channel_id, message_id, title, created_at, ack_msg_id) "
            "VALUES (?,?,?,?,?,?) ON CONFLICT(task_id) DO UPDATE SET "
            "channel_id=COALESCE(excluded.channel_id, discord_requests.channel_id), "
            "message_id=COALESCE(excluded.message_id, discord_requests.message_id), "
            "title=COALESCE(excluded.title, discord_requests.title), "
            "ack_msg_id=COALESCE(excluded.ack_msg_id, discord_requests.ack_msg_id)",
            (task_id, rec.get("channel_id"), rec.get("message_id"), rec.get("title"),
             rec.get("created_at"), rec.get("ack_msg_id")))


def upsert_question(conn: sqlite3.Connection, request_id: str, meta: dict) -> None:
    with write_tx(conn):
        conn.execute(
            "INSERT INTO questions(request_id, task_id, thread_id, parent_id, title, options_json, "
            "state, created_at, answered_at, cleaned) VALUES (?,?,?,?,?,?,?,?,?,?) "
            "ON CONFLICT(request_id) DO UPDATE SET "
            "task_id=COALESCE(excluded.task_id, questions.task_id), "
            "thread_id=COALESCE(excluded.thread_id, questions.thread_id), "
            "parent_id=COALESCE(excluded.parent_id, questions.parent_id), "
            "title=COALESCE(excluded.title, questions.title), "
            "options_json=COALESCE(excluded.options_json, questions.options_json), "
            "state=COALESCE(excluded.state, questions.state), "
            "answered_at=COALESCE(excluded.answered_at, questions.answered_at), "
            "cleaned=MAX(COALESCE(excluded.cleaned,0), COALESCE(questions.cleaned,0))",
            (request_id, meta.get("task_id"), meta.get("thread_id"), meta.get("parent_id"),
             meta.get("title"), json.dumps(meta.get("options") or [], ensure_ascii=False),
             "answered" if meta.get("answered") else ("cleaned" if meta.get("cleaned") else "open"),
             meta.get("created_at"), meta.get("answered_at"), 1 if meta.get("cleaned") else 0))


def upsert_thread(conn: sqlite3.Connection, thread_id: str, parent_id: str | None,
                  task_id: str | None, kind: str, archived: bool = False) -> None:
    with write_tx(conn):
        conn.execute(
            "INSERT INTO threads(thread_id, parent_id, task_id, kind, created_at, archived) "
            "VALUES (?,?,?,?,?,?) ON CONFLICT(thread_id) DO UPDATE SET "
            "parent_id=COALESCE(excluded.parent_id, threads.parent_id), "
            "task_id=COALESCE(excluded.task_id, threads.task_id), "
            "archived=MAX(COALESCE(excluded.archived,0), COALESCE(threads.archived,0))",
            (thread_id, parent_id, task_id, kind, int(time.time()), 1 if archived else 0))
