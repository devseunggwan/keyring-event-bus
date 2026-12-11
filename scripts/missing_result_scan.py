#!/usr/bin/env python3
"""결과 누락 적발기(missing_result_scan).

`state/dispatched.jsonl` 에 **verified:true 로 배분 기록됐지만**, 유예 시간이 지나도록
`orchestration.results` 에 해당 task_id 결과가 **하나도 없는** 작업을 찾는다.

왜 필요한가: 2026-12-06 사고 — `req-1578908341478891674` 가 dispatched.jsonl 에 verified 로
기록됐는데 results 토픽에 결과 레코드가 아예 발행되지 않아 원 디스코드 스레드 답장이 누락됐다.

2026-12-06 오탐 사고(이 수정의 계기): 유예가 600초뿐이라, PR 생성·테스트·배포까지 하는
정상 작업(11분 경과, 그 채팅은 여전히 running_work)을 "결과 누락"으로 적발했다. 그래서
(1) 유예 기본값을 45분으로 올리고, (2) **채팅 생존 여부**를 판정에 넣는다.

적발 규칙(모두 만족해야 후보):
  1) dispatched.jsonl 레코드가 `verified: true`
  2) `status` 가 종료 어휘가 아님(아직 끝나지 않은 작업). 종료 어휘는
     scripts/status_vocab.py 에서 공유한다(closed·cancelled·canceled·
     answered-in-*·*-closed). `done` 은 종료가 아니라 '결과 있음' 판정 대상이다.
     같은 task_id 가 여러 줄이면 **마지막 '비어있지 않은' status** 를 쓴다.
     status 필드가 한 번도 없던 레코드는 'status 미상'으로 보고 적발하지 않고
     `warnings` 에만 남긴다(미종료로 단정하면 오탐 — 2026-12-06).
  3) task_id 가 테스트 접두(test-/e2e-/audit-/verify-/smoke-/live-/probe)가 아님
  4) chat_id 가 placeholder(`(handled-in-console)` 등 괄호로 시작·빈 값)가 아님
  5) `orchestration.results` 에 그 task_id 결과가 없음(있으면 정상 발행)
  6) `orchestration.decision_requests` 에 그 task_id 가 없음(결정 대기 중이면 질문이 정상)

생존(liveness) 판정 — 규칙 6까지 통과한 작업에 대해:
  · chat_events 토픽(또는 chat_closed.jsonl)에 그 chat_id 의 closed/abandoned 가 있으면
      → 정상 종료됐는데 결과만 빠진 것 → **적발** (reason="no-result-after-close")
  · 종료 기록이 없고 dispatched_at 이 유예 안이면
      → 아직 일하는 중일 수 있음 → **제외**(진행 중)
  · 유예를 넘겼는데 종료 기록도 없으면
      → 진행 중인지 이 스크립트만으로는 알 수 없음 → **적발**하되
        reason="unknown-liveness" 로 구분한다(콘솔이 채팅 생존을 직접 확인하도록).

재알림 스로틀:
  같은 task_id 를 매 폴마다 다시 알리지 않는다. task_id 별 마지막 알림 시각을
  `state/missing_results.seen` 에 남기고 `MISSING_RESULT_REALERT_SECS`(기본 1800초=30분)
  간격으로만 새 알림 줄을 append 한다(훅은 새 줄에만 깨어난다).

동작:
- 결과 토픽을 **오프셋 포인터**로 따라가 새 레코드만 읽어 비용을 낮게 유지한다(재시작 생존).
- 이미 본 task_id 결과는 영속 집합(`state/missing_result_seen.json`)에 쌓아, 회전·재읽기에도
  중복 판정하지 않는다.
- 적발만 `state/missing_results.jsonl` 에 append 하고 `state/missing_results.json` 스냅샷을
  갱신한다(현재 유효 후보 목록). 스냅샷에는 스로틀과 무관하게 현재 후보 전부를 담는다.

자동 재발행은 **하지 않는다** — 결과 본문을 알 수 없으므로 콘솔이 해당 작업 채팅에
"결과 발행하라"고 지시하는 구조다.

테스트/격리용 환경변수:
  MISSING_RESULT_DISPATCHED_FILE  dispatched.jsonl 경로(기본 state/dispatched.jsonl)
  MISSING_RESULT_STATE_DIR        포인터·seen·출력 상태 디렉터리(기본 state/)
  MISSING_RESULT_RESULTS_FILE     있으면 results 토픽 대신 이 JSONL 파일에서 결과를 읽는다
  MISSING_RESULT_DECISION_REQUESTS_FILE  있으면 decision_requests 토픽 대신 이 JSONL 에서 읽는다
  MISSING_RESULT_CHAT_CLOSED_FILE 있으면 chat_closed.jsonl 경로(기본 state/chat_closed.jsonl)
  MISSING_RESULT_CHAT_EVENTS_FILE 있으면 chat_events 토픽 대신 이 JSONL 파일에서 이벤트를 읽는다
  MISSING_RESULT_GRACE_SECS       유예 초(기본 2700 = 45분)
  MISSING_RESULT_REALERT_SECS     같은 task 재알림 최소 간격(기본 1800 = 30분)
  MISSING_RESULT_MAX_AGE_SECS     이보다 오래된 배분은 판정 제외(기본 24시간)
  MISSING_RESULT_NOW              테스트용 현재시각(epoch 초 또는 ISO). 미지정 시 실제 현재시각

종료코드 0 고정(훅이 매 폴 호출). 후보가 있으면 stdout 에 "MISSING n" 을 낸다.
"""
from __future__ import annotations

import json
import os
import subprocess
import sys
from datetime import datetime, timezone, timedelta

KST = timezone(timedelta(hours=9))


def _bus_root() -> str:
    env = os.environ.get("KEYRING_BUS_ROOT")
    if env:
        return os.path.abspath(os.path.expanduser(env))
    return os.path.abspath(os.path.join(os.path.dirname(__file__), ".."))


ROOT = _bus_root()
SCRIPTS = os.path.join(ROOT, "scripts")
STATE_DIR = os.environ.get("MISSING_RESULT_STATE_DIR") or os.path.join(ROOT, "state")

DISPATCHED = os.environ.get("MISSING_RESULT_DISPATCHED_FILE") or os.path.join(STATE_DIR, "dispatched.jsonl")
RESULTS_FILE = os.environ.get("MISSING_RESULT_RESULTS_FILE")  # 있으면 토픽 대신 파일
DECISIONS_FILE = os.environ.get("MISSING_RESULT_DECISION_REQUESTS_FILE")
CHAT_EVENTS_FILE = os.environ.get("MISSING_RESULT_CHAT_EVENTS_FILE")  # 있으면 토픽 대신 파일

OUT_JSON = os.path.join(STATE_DIR, "missing_results.json")
OUT_LOG = os.path.join(STATE_DIR, "missing_results.jsonl")
SEEN_STATE = os.path.join(STATE_DIR, "missing_result_seen.json")
# task_id → 마지막 알림 시각(epoch 초) 스로틀 기록.
ALERTS_STATE = os.environ.get("MISSING_RESULT_ALERTS_FILE") or os.path.join(STATE_DIR, "missing_results.seen")
CHAT_CLOSED_FILE = os.environ.get("MISSING_RESULT_CHAT_CLOSED_FILE") or os.path.join(STATE_DIR, "chat_closed.jsonl")
RESULTS_OFFSETS = os.path.join(STATE_DIR, "missing_result.results.offsets.json")
DECISIONS_OFFSETS = os.path.join(STATE_DIR, "missing_result.decisions.offsets.json")
CHAT_EVENTS_OFFSETS = os.path.join(STATE_DIR, "missing_result.chat_events.offsets.json")

RESULTS_TOPIC = os.environ.get("MISSING_RESULT_RESULTS_TOPIC", "orchestration.results")
DECISIONS_TOPIC = os.environ.get("MISSING_RESULT_DECISIONS_TOPIC", "orchestration.decision_requests")
CHAT_EVENTS_TOPIC = os.environ.get("MISSING_RESULT_CHAT_EVENTS_TOPIC", "orchestration.chat_events")
BROKERS = os.environ.get("RPK_BROKERS", "127.0.0.1:9092")

GRACE_SECS = int(os.environ.get("MISSING_RESULT_GRACE_SECS", "2700"))
REALERT_SECS = int(os.environ.get("MISSING_RESULT_REALERT_SECS", "1800"))
# 너무 오래된 배분 기록(과거 정리 안 된 것)까지 소급해 잡으면 첫 실행에 콘솔이 폭주한다.
# 이 기간을 넘긴 배분은 판정에서 뺀다(기본 24시간).
MAX_AGE_SECS = int(os.environ.get("MISSING_RESULT_MAX_AGE_SECS", str(24 * 3600)))

# 검증용 접두. `req-` 는 실제 디스코드 요청의 정식 접두라 여기에 넣지 않는다.
TEST_PREFIX = ("e2e-", "test-", "test_", "audit-", "audit_", "verify", "smoke", "live-", "probe")

# 종료 status 어휘는 chat_reaper.py 와 공유한다(scripts/status_vocab.py 단일 출처).
# 콘솔이 새 종료 표기를 쓰면 그 파일만 고치면 된다. 여기에 어휘를 다시 적지 않는다.
sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))
from status_vocab import is_closed_status  # noqa: E402
# placeholder chat_id(콘솔이 직접 처리했거나 채팅이 없는 작업)
PLACEHOLDER_PREFIX = ("(",)


def is_test(tid: str) -> bool:
    t = (tid or "").lower()
    return any(t.startswith(p) for p in TEST_PREFIX)


def is_placeholder_chat(chat_id: str) -> bool:
    c = (chat_id or "").strip()
    if not c:
        return True
    return any(c.startswith(p) for p in PLACEHOLDER_PREFIX)


def load_json(path, default):
    try:
        with open(path) as f:
            return json.load(f)
    except Exception:
        return default


def save_json(path, obj):
    os.makedirs(os.path.dirname(path), exist_ok=True)
    tmp = path + ".tmp"
    with open(tmp, "w") as f:
        json.dump(obj, f, ensure_ascii=False, indent=2)
    os.replace(tmp, path)


def parse_ts(s):
    if not s:
        return None
    try:
        dt = datetime.fromisoformat(s)
        if dt.tzinfo is None:
            dt = dt.replace(tzinfo=KST)
        return dt
    except Exception:
        return None


def now_dt():
    raw = os.environ.get("MISSING_RESULT_NOW")
    if raw:
        try:
            return datetime.fromisoformat(raw) if not raw.isdigit() else datetime.fromtimestamp(int(raw), KST)
        except Exception:
            pass
    return datetime.now(KST)


def _iter_lines(path):
    for p in (path + ".1", path):
        try:
            with open(p) as f:
                for line in f:
                    line = line.strip()
                    if line:
                        yield line
        except FileNotFoundError:
            continue


def load_dispatched():
    """dispatched 정본 → task_id → 병합 레코드.

    정본은 keyring.db(tasks)이고, 전환 중에는 legacy dispatched.jsonl 도 합쳐 읽는다.
    단 테스트가 MISSING_RESULT_DISPATCHED_FILE 로 파일을 명시하면 그 파일만 읽는다
    (파일 입력 회귀 테스트가 DB 와 무관하게 돌게).

    같은 task_id 가 여러 줄일 수 있다(초기 배분 기록은 status 가 없고, 뒤에
    종료 status 를 담은 줄이 추가된다). 필드는 나중 줄이 이기되, **status 는
    마지막 '비어있지 않은' 값**을 채택한다. status 가 한 번도 없었으면 None 으로
    두고 `_status_seen=False` 로 표시해, 판정 로직이 '미종료'로 단정하지 않게 한다.
    """
    import state_db
    if os.environ.get("MISSING_RESULT_DISPATCHED_FILE"):
        # 파일 명시(테스트): 그 파일(+회전본)만 읽는다.
        merged = {}
        for line in _iter_lines(DISPATCHED):
            try:
                r = json.loads(line)
            except Exception:
                continue
            tid = r.get("task_id")
            if not tid:
                continue
            cur = merged.get(tid)
            if cur is None:
                cur = {"_status_seen": False}
                merged[tid] = cur
            for k, v in r.items():
                if k == "status":
                    continue
                cur[k] = v
            st = r.get("status")
            if st is not None and str(st).strip() != "":
                cur["status"] = st
                cur["_status_seen"] = True
            cur.setdefault("status", None)
        return merged
    # 정본: DB ∪ legacy dispatched.jsonl.
    conn = state_db.init_db(path=os.path.join(STATE_DIR, "keyring.db"))
    try:
        return state_db.dispatched_merged_with_legacy(conn, DISPATCHED)
    finally:
        conn.close()


def _result_ids_from_records(records):
    ids = set()
    for v in records:
        if not isinstance(v, dict):
            continue
        tid = v.get("task_id") or v.get("request_id") or ""
        if tid:
            ids.add(tid)
    return ids


def _read_file_results(path):
    """JSONL 파일에서 결과 레코드를 읽어 task_id 집합을 만든다(테스트/격리)."""
    out = set()
    try:
        with open(path) as f:
            for line in f:
                line = line.strip()
                if not line:
                    continue
                try:
                    rec = json.loads(line)
                except Exception:
                    continue
                val = rec.get("value") if isinstance(rec.get("value"), (dict, str)) else rec
                if isinstance(val, str):
                    try:
                        val = json.loads(val)
                    except Exception:
                        val = {}
                out |= _result_ids_from_records([val or {}])
    except FileNotFoundError:
        pass
    return out


def _consume_topic_ids(topic, offset_path, seen_ids):
    """consume_new.py 로 새 레코드만 읽어 task_id 를 seen_ids 에 누적한다(오프셋은 호출자가 지정한 파일)."""
    helper = os.path.join(SCRIPTS, "consume_new.py")
    if not os.path.exists(helper):
        return
    p = subprocess.run([helper, topic, offset_path, "--max", "500"],
                       capture_output=True, env=dict(os.environ, RPK_BROKERS=BROKERS))
    new_ids = []
    for line in (p.stdout.decode() or "").splitlines():
        line = line.strip()
        if not line:
            continue
        try:
            rec = json.loads(line)
            val = rec.get("value")
            val = json.loads(val) if isinstance(val, str) else (val or {})
        except Exception:
            continue
        tid = val.get("task_id") or val.get("request_id") or ""
        if tid:
            new_ids.append(tid)
    seen_ids |= set(new_ids)


# ---------------------------------------------------------------------------
# 생존(liveness) 판정: chat_id → closed/abandoned
# ---------------------------------------------------------------------------

def _fold_event(closed_chats, ev):
    """chat_events 한 건을 closed_chats 에 반영한다."""
    if not isinstance(ev, dict):
        return
    chat_id = ev.get("chat_id")
    event = ev.get("event")
    if not chat_id or not event:
        return
    if event in ("closed", "abandoned"):
        closed_chats[chat_id] = event


def load_closed_chats():
    """chat_closed.jsonl 과 chat_events 토픽(오프셋 포인터)을 합쳐 chat_id → 종료 종류."""
    closed = {}

    # 1) chat_closed.jsonl (콘솔이 채팅 정리 뒤 기록하는 로컬 로그)
    for line in _iter_lines(CHAT_CLOSED_FILE):
        try:
            r = json.loads(line)
        except Exception:
            continue
        cid = r.get("chat_id")
        status = (r.get("status") or "").lower()
        if cid and status in ("closed", "abandoned"):
            closed[cid] = status

    # 2) chat_events 토픽(있으면 파일). 파일 모드면 매번 전부 읽는다(테스트).
    if CHAT_EVENTS_FILE:
        try:
            with open(CHAT_EVENTS_FILE) as f:
                for line in f:
                    line = line.strip()
                    if not line:
                        continue
                    try:
                        rec = json.loads(line)
                    except Exception:
                        continue
                    val = rec.get("value") if isinstance(rec.get("value"), (dict, str)) else rec
                    if isinstance(val, str):
                        try:
                            val = json.loads(val)
                        except Exception:
                            val = {}
                    _fold_event(closed, val or {})
        except FileNotFoundError:
            pass
    else:
        helper = os.path.join(SCRIPTS, "consume_new.py")
        if os.path.exists(helper):
            p = subprocess.run([helper, CHAT_EVENTS_TOPIC, CHAT_EVENTS_OFFSETS, "--max", "500"],
                               capture_output=True, env=dict(os.environ, RPK_BROKERS=BROKERS))
            for line in (p.stdout.decode() or "").splitlines():
                line = line.strip()
                if not line:
                    continue
                try:
                    rec = json.loads(line)
                    val = rec.get("value")
                    val = json.loads(val) if isinstance(val, str) else (val or {})
                except Exception:
                    continue
                _fold_event(closed, val)

    return closed


def main() -> int:
    os.makedirs(STATE_DIR, exist_ok=True)
    st = load_json(SEEN_STATE, {})
    seen_results = set(st.get("result_task_ids", []))
    seen_decisions = set(st.get("decision_task_ids", []))

    # task_id → 마지막 알림 시각(epoch 초). 스로틀용.
    alerts = load_json(ALERTS_STATE, {})
    if not isinstance(alerts, dict):
        alerts = {}

    # 1) 결과 task_id 집합을 모은다(파일 또는 토픽 포인터).
    if RESULTS_FILE:
        seen_results |= _read_file_results(RESULTS_FILE)
    else:
        _consume_topic_ids(RESULTS_TOPIC, RESULTS_OFFSETS, seen_results)

    # 2) decision_requests 에 올라간 task_id 를 모은다(결정 대기는 결과 누락이 아니다).
    if DECISIONS_FILE:
        seen_decisions |= _read_file_results(DECISIONS_FILE)
    else:
        _consume_topic_ids(DECISIONS_TOPIC, DECISIONS_OFFSETS, seen_decisions)

    # 3) 채팅 생존 상태(closed/abandoned)를 모은다.
    closed_chats = load_closed_chats()

    # 4) dispatched 를 훑어 후보를 뽑는다.
    now = now_dt()
    now_epoch = now.timestamp()
    dispatched = load_dispatched()
    missing = []
    warnings = []
    for tid, r in dispatched.items():
        if r.get("verified") is not True:
            continue
        if is_test(tid):
            continue
        chat_id = r.get("chat_id")
        if is_placeholder_chat(chat_id):
            continue

        # 판정 순서(명확히):
        #   1) 결과가 results 에 있음 → 정상(무시).
        #   2) 결과 없음 + status 가 종료 어휘(closed·answered-in-*·*-closed) → 정상 종료(무시).
        #   3) 결과 없음 + status 가 종료가 아님 → 적발(아래 liveness 판정으로).
        # `done` 은 종료 어휘가 아니라 여기서 걸리지 않는다 → 결과 없으면 적발된다.
        if tid in seen_results:
            continue
        status = r.get("status")
        if is_closed_status(status):
            continue
        # status 필드가 한 번도 없던 레코드(초기 배분 기록만 있는 경우)는
        # 종료/진행 여부를 판정할 수 없다. 미종료로 단정해 적발(콘솔 wake)하지 않고
        # **경고로만** 남긴다(오탐 방지). 콘솔이 나중에 종료 status 를 덧붙이면 종료로 판정된다.
        if not r.get("_status_seen"):
            ts0 = parse_ts(r.get("dispatched_at") or r.get("ts") or "")
            age0 = (now - ts0).total_seconds() if ts0 else None
            warnings.append({
                "task_id": tid,
                "chat_id": chat_id,
                "age_secs": int(age0) if age0 is not None else None,
                "reason": "status-unknown",
            })
            continue
        # 결정 대기 중이면 결과 대신 질문이 정상이다(누락 아님).
        if tid in seen_decisions:
            continue
        ts = parse_ts(r.get("dispatched_at") or r.get("ts") or "")
        if not ts:
            continue
        age = (now - ts).total_seconds()
        if age > MAX_AGE_SECS:
            continue

        chat_ended = closed_chats.get(chat_id or "")
        if chat_ended:
            # 채팅이 정상 종료됐는데 결과만 없다 → 확실한 누락.
            reason = "no-result-after-close"
            liveness = chat_ended
        else:
            # 종료 기록 없음: 유예 안이면 아직 일하는 중일 수 있으니 제외.
            if age < GRACE_SECS:
                continue
            # 유예를 넘겼는데 종료 기록도 없다 → 생존을 확인할 수 없다.
            reason = "unknown-liveness"
            liveness = "unknown"

        missing.append({
            "task_id": tid,
            "chat_id": chat_id,
            "age_secs": int(age),
            "dispatched_at": r.get("dispatched_at") or r.get("ts"),
            "reason": reason,
            "liveness": liveness,
        })

    missing.sort(key=lambda x: x["age_secs"], reverse=True)

    # 스냅샷을 먼저 저장(훅이 현재 유효 후보를 읽는다).
    # warnings 는 'status 미상'으로 적발하지 않은 참고 목록이다(콘솔 wake 대상 아님).
    out = {"generated_at": now.isoformat(), "grace_secs": GRACE_SECS,
           "realert_secs": REALERT_SECS,
           "missing": missing, "warnings": warnings,
           "counts": {"dispatched": len(dispatched), "missing": len(missing),
                      "warnings": len(warnings)}}
    save_json(OUT_JSON, out)

    # 스로틀: task_id 별 마지막 알림 시각에서 REALERT_SECS 가 지난 것만 새 줄로 남긴다.
    new_logged = 0
    with open(OUT_LOG, "a") as f:
        for m in missing:
            tid = m["task_id"]
            last = alerts.get(tid)
            try:
                last = float(last)
            except (TypeError, ValueError):
                last = None
            if last is not None and (now_epoch - last) < REALERT_SECS:
                continue  # 최근에 이미 알림 → 다시 깨우지 않는다
            f.write(json.dumps({**m, "ts": now.isoformat()}, ensure_ascii=False) + "\n")
            alerts[tid] = now_epoch
            new_logged += 1

    # 더 이상 후보가 아닌 task 는 스로틀 기록에서 정리(작아진다).
    live_ids = {m["task_id"] for m in missing}
    alerts = {k: v for k, v in alerts.items() if k in live_ids}
    # 크기 상한(오래된 것부터 정리).
    if len(alerts) > 5000:
        keep = sorted(alerts.items(), key=lambda kv: kv[1])[-5000:]
        alerts = dict(keep)
    save_json(ALERTS_STATE, alerts)

    # 상태 저장(영속 집합). 크기 상한으로 오래된 것은 정리.
    st = {
        "result_task_ids": sorted(seen_results)[-5000:],
        "decision_task_ids": sorted(seen_decisions)[-5000:],
    }
    save_json(SEEN_STATE, st)

    if missing:
        print(f"MISSING {len(missing)} (new_logged={new_logged})")
        for m in missing:
            print(f"  MISSING {m['task_id']} chat={m['chat_id']} age={m['age_secs']}s "
                  f"reason={m['reason']}")
    else:
        print(f"missing_result: none (dispatched={len(dispatched)})")
    if warnings:
        print(f"WARN status-unknown {len(warnings)} (적발 아님, 참고)")
    return 0


if __name__ == "__main__":
    sys.exit(main())
