#!/usr/bin/env python3
"""사이드 채팅 자동 정리 판정기(chat_reaper).

결과가 발행된 작업의 사이드 채팅 중 **지워도 되는 것**을 자동으로 골라 목록화한다.
- 삭제 도구(chat_delete/chat_archive)는 콘솔 에이전트만 갖는다. 이 스크립트는
  "무엇을 지워도 되는지"만 순수 로직으로 판정해 state/chat_reap_ready.json 에 쓴다.
  콘솔은 이 목록을 그대로 실행(chat_delete)하고 state/chat_closed.jsonl 에 기록하면 된다.

## 왜 chat 단위로 판정하는가 (2026-12-06 결함 수정)

한 채팅에 task 가 **여럿** 물릴 수 있다(같은 주제 후속 지시). 예전 판정은 results 토픽에
등장한 task 만 봤기 때문에, task A 결과(done)가 오면 그 채팅을 곧바로 `ready` 로 올렸다.
그런데 **같은 채팅에 task B 가 아직 진행 중**(dispatched 엔 있는데 결과가 없음)이면,
그대로 지우면 살아 있는 세션을 날린다. 실례: chat 4fd24696 — A(설계 문서, done) +
B(grilling 지시, 결과 없음). reaper 가 ready 로 올렸고 훅이 보류해 막았다.

그래서 이제 **chat↔task 관계를 한 출처가 아니라 세 출처로** 본다:
  · `orchestration.results`  — 결과가 발행된 task(그 task 는 끝난 것으로 본다)
  · `state/dispatched.jsonl` — 어떤 task 가 어느 채팅에 배분됐는지(chat↔task 정본 매핑)
  · `state/chat_closed.jsonl` — 이미 정리(삭제)된 채팅

## 판정 규칙(안전 우선)

  · 어떤 채팅을 `ready` 로 올리려면, 그 채팅에 걸린 **모든** task 가 "끝났"어야 한다.
    끝났음 = results 에 결과가 있음 **또는** status 가 명시적 종료(test-closed/closed/
    cancelled/abandoned/answered-*).
  · 그 채팅에 **활성 task**(결과도 없고 종료 status 도 아님)가 하나라도 있으면 `held`
    로 강등하고 사유에 `active-task:<task_id>` 처럼 어느 task 때문인지 남긴다.
  · status == "done" 인 결과만 정리 후보. failed / needs_user / 그 밖의 status 는 보류.
  · needs_user:true 필드가 있으면 보류(사용자 답 대기).
  · chat_id 가 없거나 placeholder(e2e-no-chat, (handled-in-console) 등)면 제외.
  · 보호 채팅(고정 콘솔, Main chat)은 절대 제외.
  · 이미 chat_closed.jsonl 에 있거나 dispatched.jsonl 에 종료 status(closed·
    cancelled·abandoned·answered-in-*·*-closed, scripts/status_vocab.py 공유)로
    기록됐으면 제외.
  · E2E/test 접두 task 는 실제 작업이 아니므로 **정리 대상에 포함**(먼저 치운다).
    단, test 접두 task 는 **다른 채팅을 held 로 만들지 않는다**(오탐 방지).
  · chat_id 해석은 **dispatched.jsonl 매핑을 우선**하고, 없을 때만 결과의 chat_id 를 쓴다.
    (예전엔 결과의 chat_id 를 먼저 봐서 콘솔 채팅을 held 로 오판했다 — 같은 뿌리.)

## 재평가 방식

판정은 매 폴마다 **지금까지 결과가 발행된 모든 task**(영속 store)를 대상으로 다시 돈다.
그래야 "A 는 held 였는데 B 가 끝나 이제 채팅을 지워도 되는" 경우가 다음 폴에서 ready 로
넘어간다(예전엔 이번 폴의 새 결과만 봐서 놓쳤다). 이미 로그에 남긴 chat 은 재기록하지 않는다.

입력: orchestration.results(오프셋 포인터), state/dispatched.jsonl, state/chat_closed.jsonl
출력: state/chat_reap_ready.json  {generated_at, ready:[{task_id,chat_id,status,reason}], held:[...]}
      state/chat_reap_ready.jsonl (신규 후보 append 로그)

테스트/격리용 환경변수(브로커 없이 파일 입력으로 판정 로직만 검증):
  CHAT_REAPER_STATE_DIR        포인터·seen·출력 상태 디렉터리(기본 state/)
  CHAT_REAPER_DISPATCHED_FILE  dispatched.jsonl 경로
  CHAT_REAPER_CHAT_CLOSED_FILE chat_closed.jsonl 경로
  CHAT_REAPER_RESULTS_FILE     있으면 results 토픽 대신 이 JSONL 파일에서 결과를 읽는다
"""
from __future__ import annotations

import json
import os
import subprocess
import sys
from datetime import datetime, timezone, timedelta
from pathlib import Path

# 종료 status 어휘는 missing_result_scan.py 와 공유한다(scripts/status_vocab.py 단일 출처).
sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))
from status_vocab import is_closed_status  # noqa: E402


def _bus_root() -> str:
    """Harness root: KEYRING_BUS_ROOT if set, else the checkout this file lives in."""
    env = os.environ.get("KEYRING_BUS_ROOT")
    if env:
        return os.path.abspath(os.path.expanduser(env))
    return str(Path(__file__).resolve().parent.parent)


ROOT = _bus_root()
STATE = os.environ.get("CHAT_REAPER_STATE_DIR") or os.path.join(ROOT, "state")
OFFS = os.path.join(STATE, "reaper.result_offsets.json")
SEEN = os.path.join(STATE, "reaper.results_seen.json")
DISPATCHED = os.environ.get("CHAT_REAPER_DISPATCHED_FILE") or os.path.join(STATE, "dispatched.jsonl")
CLOSED = os.environ.get("CHAT_REAPER_CHAT_CLOSED_FILE") or os.path.join(STATE, "chat_closed.jsonl")
RESULTS_FILE = os.environ.get("CHAT_REAPER_RESULTS_FILE")  # 있으면 토픽 대신 파일
READY = os.path.join(STATE, "chat_reap_ready.json")
READY_LOG = os.path.join(STATE, "chat_reap_ready.jsonl")
RESULTS_TOPIC = os.environ.get("CHAT_REAPER_RESULTS_TOPIC", "orchestration.results")
BROKERS = os.environ.get("RPK_BROKERS", "127.0.0.1:9092")
KST = timezone(timedelta(hours=9))
# 이 시간 안에 새 작업이 배분된 채팅은 정리하지 않는다. 결과가 done 이어도 후속 지시가
# 방금 들어왔을 수 있다(2026-12-13 실사례). 기본 2시간.
RECENT_DISPATCH_WINDOW_SECS = float(os.environ.get("REAPER_RECENT_DISPATCH_SECS", str(2 * 3600)))

# 절대 지우면 안 되는 채팅
PROTECTED_CHATS = {
    "fcef37cf-8f8e-4e88-94a4-775c702ce141",  # 오케스트레이터 콘솔 (고정)
}
# placeholder / 지울 채팅이 없는 값(콘솔이 직접 처리했다고 적은 표기도 포함)
NO_CHAT = {"", "e2e-no-chat", "none", "null", "0", "(handled-in-console)", "handled-in-console"}
TEST_PREFIX = ("e2e-", "test-", "test_", "audit-", "audit_", "verify", "smoke", "live-", "probe")

# task/status 가 "끝났"음을 뜻하는 명시적 종료 상태.
#  · closed        : 정상 정리
#  · cancelled     : 취소
#  · test-closed   : 테스트 요청 종료
#  · abandoned     : 브리프 전달 실패로 정리
#  · answered-*    : 콘솔/채팅/스레드에서 직접 답변해 종료(결과를 results 로 안 낸다)
# 어휘는 scripts/status_vocab.py 에서 공유한다(단일 출처). 여기서 다시 정의하지 않는다.
def is_terminal_status(status) -> bool:
    return is_closed_status(status)


def is_test(tid: str) -> bool:
    t = (tid or "").lower()
    return any(t.startswith(p) for p in TEST_PREFIX)


def is_placeholder_chat(chat_id: str) -> bool:
    c = (chat_id or "").strip()
    if not c:
        return True
    return c in NO_CHAT or c.startswith("(")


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


def _iter_lines(path):
    """회전본(.1)과 현재 파일을 함께 읽는다."""
    for p in (path + ".1", path):
        try:
            with open(p) as f:
                for line in f:
                    line = line.strip()
                    if line:
                        yield line
        except FileNotFoundError:
            continue


def _slim(res: dict) -> dict:
    """결과에서 판정에 필요한 필드만 남긴다(영속 store 크기 억제)."""
    return {
        "status": res.get("status") or "",
        "needs_user": res.get("needs_user") is True,
        "chat_id": res.get("chat_id") or "",
    }


def consume_new(offsets_path: str) -> list[dict]:
    helper = os.path.join(ROOT, "scripts", "consume_new.py")
    p = subprocess.run([helper, RESULTS_TOPIC, offsets_path, "--max", "200"],
                       capture_output=True, env=dict(os.environ, RPK_BROKERS=BROKERS))
    out = []
    for line in (p.stdout.decode() or "").splitlines():
        line = line.strip()
        if not line:
            continue
        try:
            rec = json.loads(line)
            val = rec.get("value")
            rec["parsed"] = json.loads(val) if isinstance(val, str) else (val or {})
            out.append(rec)
        except Exception:
            continue
    return out


def build_dispatch_index() -> tuple[dict, dict]:
    """dispatched 정본 → (task_id→최신 레코드, chat_id→[task_id...]).

    정본은 keyring.db(tasks). 전환 중에는 legacy dispatched.jsonl 도 합친다.
    테스트가 CHAT_REAPER_DISPATCHED_FILE 로 파일을 명시하면 그 파일만 읽는다.

    같은 task 가 여러 줄(재기록·종료 기록)이면 나중 줄이 이긴다.
    chat→task 색인에는 test 접두 task 와 placeholder chat 은 넣지 않는다
    (test task 가 다른 채팅을 held 로 만들면 오탐이 된다).
    """
    import state_db
    if os.environ.get("CHAT_REAPER_DISPATCHED_FILE"):
        task_to_rec: dict[str, dict] = {}
        for line in _iter_lines(DISPATCHED):
            try:
                r = json.loads(line)
            except Exception:
                continue
            tid = r.get("task_id")
            if tid:
                task_to_rec[tid] = r  # 나중 레코드가 이긴다
    else:
        conn = state_db.init_db(path=os.path.join(STATE, "keyring.db"))
        try:
            merged = state_db.dispatched_merged_with_legacy(conn, DISPATCHED)
        finally:
            conn.close()
        task_to_rec = {tid: {k: v for k, v in rec.items() if not k.startswith("_")}
                       for tid, rec in merged.items()}

    chat_to_tasks: dict[str, list[str]] = {}
    for tid, r in task_to_rec.items():
        if is_test(tid):
            continue
        cid = r.get("chat_id")
        if not cid or is_placeholder_chat(cid):
            continue
        chat_to_tasks.setdefault(cid, []).append(tid)
    return task_to_rec, chat_to_tasks


def closed_chats() -> set:
    """이미 정리된 chat_id 집합.

    **`reopened` 기록은 빼야 한다.** 후속 작업이 다시 배분돼 정리를 취소한 채팅을
    closed 로 계속 읽으면, 그 채팅은 영원히 정리 대상에서 빠진다(2026-12-13 실사례:
    chat 775202e0 — closed 기록 뒤 reopened 로 정정됐는데도 closed 로 남아 있었다).
    """
    s = set()
    for line in _iter_lines(CLOSED):
        try:
            r = json.loads(line)
        except Exception:
            continue
        cid = r.get("chat_id")
        if not cid:
            continue
        if (r.get("status") or "").strip().lower() == "reopened":
            s.discard(cid)
            continue
        s.add(cid)
    return s


def _read_file_results(path) -> dict:
    """JSONL 파일에서 결과 레코드를 읽어 task_id→결과 dict 로 만든다(테스트/격리)."""
    out: dict[str, dict] = {}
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
                if not isinstance(val, dict):
                    continue
                tid = val.get("task_id") or ""
                if tid:
                    out[tid] = val
    except FileNotFoundError:
        pass
    return out


def _active_tasks(chat_id: str, chat_to_tasks: dict, task_to_rec: dict,
                  results_store: dict) -> list[str]:
    """그 채팅에 걸린 task 중 '아직 끝나지 않은' 것들.

    끝났음 = 결과가 있음(results_store) 또는 status 가 명시적 종료.
    결과도 없고 종료 status 도 아니면 활성(진행 중일 수 있음) → held 사유.
    """
    active = []
    for tid in chat_to_tasks.get(chat_id, []):
        rec = task_to_rec.get(tid, {})
        if is_terminal_status(rec.get("status")):
            continue
        if tid in results_store:
            continue
        active.append(tid)
    return active


def _recently_dispatched(chat_id: str, task_to_rec: dict, window_secs: float) -> str | None:
    """그 채팅에 최근 window 안에 배분된 task 가 있으면 그 task_id 를 돌려준다.

    왜: 결과가 done 이어도 그 채팅에서 **방금** 새 작업이 시작됐을 수 있다(후속 지시).
    리퍼가 dispatched 스냅샷만 보면 살아 있는 대화를 '정리해도 됨'으로 올린다
    (2026-12-13 실사례: 헌책 조사 채팅에 후속 답이 배분된 직후 ready 판정).
    """
    now = datetime.now(KST)
    newest = None
    for tid, rec in task_to_rec.items():
        if rec.get("chat_id") != chat_id:
            continue
        ts = rec.get("dispatched_at") or rec.get("dispatched_ts")
        if not ts:
            continue
        try:
            t = datetime.fromisoformat(str(ts))
        except Exception:
            continue
        if t.tzinfo is None:
            t = t.replace(tzinfo=KST)
        age = (now - t).total_seconds()
        if 0 <= age < window_secs:
            if newest is None or age < newest[0]:
                newest = (age, tid)
    return newest[1] if newest else None


def classify(results_store: dict, task_to_rec: dict, chat_to_tasks: dict,
             already_closed: set, closed_tasks: set, recent_window_secs: float = 0):
    """순수 판정 로직. (ready, held) 를 돌려준다. 브로커·파일 없이 테스트 가능.

    results_store : 지금까지 결과가 발행된 모든 task {task_id: {status,needs_user,chat_id}}
    task_to_rec   : dispatched.jsonl 의 task_id→최신 레코드
    chat_to_tasks : chat_id→[그 채팅에 배분된 task_id...]
    already_closed: 이미 정리된 chat_id 집합(chat_closed.jsonl)
    closed_tasks  : dispatched 에 status=closed 로 기록된 task_id 집합
    """
    ready, held = [], []
    for tid, res in results_store.items():
        status = (res.get("status") or "").strip()
        needs_user = res.get("needs_user") is True
        # chat_id 해석: dispatched 매핑 우선, 없을 때만 결과의 chat_id.
        disp_rec = task_to_rec.get(tid, {})
        chat_id = disp_rec.get("chat_id") or res.get("chat_id") or ""

        if needs_user:
            if not is_test(tid):
                held.append({"task_id": tid, "chat_id": chat_id, "status": status,
                             "reason": "needs_user"})
            continue
        if status != "done":
            if not is_test(tid):
                held.append({"task_id": tid, "chat_id": chat_id, "status": status,
                             "reason": f"status={status or 'none'}"})
            continue
        if is_placeholder_chat(chat_id):
            # 지울 채팅이 없다(테스트/플레이스홀더 포함). 정리할 것 없음.
            continue
        if chat_id in PROTECTED_CHATS:
            held.append({"task_id": tid, "chat_id": chat_id, "status": status,
                         "reason": "protected"})
            continue
        if tid in closed_tasks or chat_id in already_closed:
            continue  # 이미 정리됨

        # ★ 핵심: 이 채팅에 아직 끝나지 않은 task 가 있으면 지우면 안 된다.
        active = _active_tasks(chat_id, chat_to_tasks, task_to_rec, results_store)
        if active:
            held.append({"task_id": tid, "chat_id": chat_id, "status": status,
                         "reason": f"active-task:{active[0]}",
                         "active_tasks": active})
            continue

        # 방금 새 작업이 배분된 채팅은 아직 살아 있다 — 정리하지 않는다.
        if recent_window_secs > 0:
            hot = _recently_dispatched(chat_id, task_to_rec, recent_window_secs)
            if hot:
                held.append({"task_id": tid, "chat_id": chat_id, "status": status,
                             "reason": f"recent-dispatch:{hot}", "active_tasks": [hot]})
                continue

        ready.append({"task_id": tid, "chat_id": chat_id, "status": status,
                      "reason": "done" + (" (test)" if is_test(tid) else "")})
    return ready, held


def prune_results(results_store: dict, task_to_rec: dict, already_closed: set) -> dict:
    """이미 정리된(closed) 채팅에만 걸린 결과는 더 이상 판정에 영향을 주지 않으므로 버린다.

    **열려 있는 채팅의 결과는 절대 버리지 않는다** — 크기 상한으로 오래된 결과를 자르면
    needs_user/활성 근거가 사라져 그 채팅이 ready 로 잘못 넘어갈 수 있다(CodeRabbit Major).
    열린 채팅 수는 자연히 작으므로, closed 채팅 결과만 정리하면 크기가 유지된다.
    """
    keep = {}
    for tid, res in results_store.items():
        chat_id = task_to_rec.get(tid, {}).get("chat_id") or res.get("chat_id") or ""
        if is_placeholder_chat(chat_id):
            continue  # 지울 채팅이 없는 결과 → 판정에 영향 없음
        if chat_id in already_closed:
            continue  # 정리 끝난 채팅 → 근거 보존 불필요
        keep[tid] = res
    return keep


def main() -> int:
    os.makedirs(STATE, exist_ok=True)
    seen_state = load_json(SEEN, {})
    results_store = seen_state.get("results", {}) if isinstance(seen_state, dict) else {}
    if not isinstance(results_store, dict):
        results_store = {}
    # 마이그레이션: 영속 store 가 없는 첫 실행이면 오프셋을 0 부터 다시 읽어
    # (results 토픽 retention 안의) 기존 결과를 store 에 채운다. 안 그러면 예전에
    # 소비한 task 가 store 에 없어 "활성 task" 로 오판돼 채팅이 영영 held 로 남는다.
    # consume_new 는 **파일 경로**의 오프셋을 읽으므로, 마이그레이션이면 존재하지 않는
    # 별도 경로를 넘겨 0 부터 읽게 한다(기존 OFFS 파일을 stale 포인터로 물려주지 않는다).
    migrating = not os.path.exists(SEEN)
    read_offsets_path = os.path.join(STATE, "reaper.result_offsets.migrating.json") if migrating else OFFS
    if migrating:
        try:
            os.remove(read_offsets_path)
        except FileNotFoundError:
            pass
    offs = load_json(OFFS, {}) if not migrating else {}

    task_to_rec, chat_to_tasks = build_dispatch_index()
    closed_tasks = {tid for tid, r in task_to_rec.items()
                    if (r.get("status") or "").lower() == "closed"}
    already_closed = closed_chats()

    # 새 결과를 영속 store 에 병합한다(같은 task 재발행 시 최신 우선).
    # 오프셋은 **store 저장 뒤에** 전진시킨다(중간 크래시 시 재읽기로 결과 유실 방지).
    if RESULTS_FILE:
        for tid, res in _read_file_results(RESULTS_FILE).items():
            results_store[tid] = _slim(res)
    else:
        for rec in consume_new(read_offsets_path):
            part = str(rec.get("partition"))
            nxt = int(rec.get("offset", 0)) + 1
            res = rec.get("parsed") or {}
            tid = res.get("task_id") or ""
            if tid:
                results_store[tid] = _slim(res)
            offs[part] = nxt

    ready, held = classify(results_store, task_to_rec, chat_to_tasks,
                           already_closed, closed_tasks,
                           recent_window_secs=RECENT_DISPATCH_WINDOW_SECS)

    # 안전 규칙(이중 방어): 같은 chat_id 가 ready 와 held 에 동시에 나오면 held 로 강등.
    held_chats = {h["chat_id"] for h in held if h.get("chat_id")}
    ready = [r for r in ready if r["chat_id"] not in held_chats]
    # 같은 chat_id 가 ready 에 여러 번(여러 task) 나오면 하나만 남긴다(중복 삭제 방지).
    _seen_ready, _dedup = set(), []
    for r in ready:
        if r["chat_id"] in _seen_ready:
            continue
        _seen_ready.add(r["chat_id"])
        _dedup.append(r)
    ready = _dedup

    # 신규 후보만 로그에 남긴다(반복 기록 방지).
    prev_ids = set()
    try:
        with open(READY_LOG) as f:
            for line in f:
                line = line.strip()
                if not line:
                    continue
                try:
                    prev_ids.add(json.loads(line).get("chat_id"))
                except Exception:
                    continue
    except FileNotFoundError:
        pass
    with open(READY_LOG, "a") as f:
        for r in ready:
            if r["chat_id"] not in prev_ids:
                f.write(json.dumps({**r, "ts": datetime.now(KST).isoformat()},
                                   ensure_ascii=False) + "\n")

    # 영속 store 저장: 닫힌 채팅의 결과만 정리(열린 채팅 근거는 보존). 그 뒤 오프셋 전진.
    results_store = prune_results(results_store, task_to_rec, already_closed)
    save_json(SEEN, {"results": results_store})
    if not RESULTS_FILE:
        save_json(OFFS, offs)
        if migrating:
            # 마이그레이션 완료 — 임시 오프셋 파일 정리.
            try:
                os.remove(read_offsets_path)
            except FileNotFoundError:
                pass

    out = {"generated_at": datetime.now(KST).isoformat(), "ready": ready, "held": held}
    save_json(READY, out)
    print(f"reaper: ready={len(ready)} held={len(held)}", flush=True)
    for r in ready:
        print(f"  READY {r['task_id']} chat={r['chat_id']} {r['reason']}", flush=True)
    for h in held:
        print(f"  HELD  {h['task_id']} chat={h['chat_id']} {h['reason']}", flush=True)
    return 0


if __name__ == "__main__":
    sys.exit(main())
