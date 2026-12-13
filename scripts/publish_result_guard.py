#!/usr/bin/env python3
"""publish-result 멱등성 게이트 — 같은 task_id 로 done 결과가 이미 발행됐으면 재발행을 막는다.

배경(2026-12-12 승관님 "이렇게 앞으로 보내지마라"): `router.sh publish-result` 에 멱등성
게이트가 없어 같은 task_id 로 결과가 9건까지 중복 발행됐고, 그 결과가 폴백 스레드 하나에
몰려 어느 요청의 결과인지 구분할 수 없었다.

규칙(승관님 지시 그대로):
  · **순수 중복(done → done)만** 막는다. 같은 task_id 로 이미 status=done 결과가 있으면
    이번 done 발행은 건너뛴다.
  · **상태가 바뀌는 재발행은 통과**시킨다: 이전이 failed/needs_user 등이었다가 done 이 되거나,
    이번 결과가 done 이 아니면(needs_user·failed·그 밖) 항상 발행한다.
  · 재발행이 정당한 경우(실패 후 재시도로 상태가 바뀜)를 막지 않는다.

두 소스를 함께 본다(둘 중 하나라도 '이미 done'이면 중복):
  1) 발행 시점 원장 `state/publish_result_seen.json` — 브리지 소비 전이라도 publish 시점에
     바로 잡힌다(가장 빠른 게이트). flock 으로 동시 발행을 직렬화한다.
  2) DB `results` 테이블 — 브리지가 착지시킨 결과 원장. 게이트 도입 전 발행분도 잡는다.

사용법(router.sh publish-result 가 호출):
  publish_result_guard.py check  '<json>'   → 0=발행 허용, 10=중복이라 건너뜀, 그 밖=오류(허용)
  publish_result_guard.py commit '<json>'   → 발행 성공 뒤 원장에 status 기록(멱등)
"""
from __future__ import annotations

import fcntl
import json
import os
import sys

ROOT = os.environ.get("KEYRING_BUS_ROOT") or os.path.abspath(
    os.path.join(os.path.dirname(__file__), ".."))
STATE = os.path.join(ROOT, "state")
SEEN_PATH = os.path.join(STATE, "publish_result_seen.json")

sys.path.insert(0, os.path.join(ROOT, "scripts"))
try:
    import status_vocab  # noqa: E402
except Exception:  # pragma: no cover - 방어적
    status_vocab = None

ALLOW = 0
DUPLICATE = 10


def _norm_status(res: dict) -> str:
    """결과 status 를 비교용으로 정규화한다(needs_user True 는 'needs_user')."""
    if res.get("needs_user") is True:
        return "needs_user"
    st = res.get("status")
    if status_vocab is not None:
        return status_vocab.normalize(st)
    return (st or "").strip().lower()


def _is_done(status_norm: str) -> bool:
    if status_vocab is not None:
        return status_vocab.is_done_status(status_norm)
    return status_norm == "done"


def _fingerprint(res: dict) -> str:
    """결과 내용 지문 — 같은 task_id 라도 내용이 바뀌면 다른 값이 된다.

    '순수 중복'만 막기 위한 것이다. 요약·판정·needs_user 등이 달라졌다면(작업자가
    내용을 고쳐 다시 보낸 경우) 지문이 달라져 재발행이 통과한다.
    """
    import hashlib
    payload = {
        "status": _norm_status(res),
        "summary": (res.get("summary") or "") if isinstance(res.get("summary"), str) else "",
        # detail(#59): 상세만 다른 결과가 순수 중복으로 오판돼 버려지지 않게 지문에 넣는다.
        "detail": (res.get("detail") or "") if isinstance(res.get("detail"), str) else "",
        "needs_user": res.get("needs_user") is True,
        "decisions": res.get("decisions") or [],
    }
    raw = json.dumps(payload, ensure_ascii=False, sort_keys=True)
    return hashlib.sha256(raw.encode("utf-8")).hexdigest()[:16]


def _load_seen() -> dict:
    try:
        with open(SEEN_PATH, encoding="utf-8") as f:
            d = json.load(f)
        return d if isinstance(d, dict) else {}
    except (OSError, ValueError):
        return {}


def _save_seen(d: dict) -> None:
    os.makedirs(STATE, exist_ok=True)
    tmp = SEEN_PATH + ".tmp"
    with open(tmp, "w", encoding="utf-8") as f:
        json.dump(d, f, ensure_ascii=False)
    os.replace(tmp, SEEN_PATH)


def _db_has_done(task_id: str) -> bool:
    """DB results 원장에 이 task_id 의 done 결과가 있는지(있으면 중복 후보)."""
    try:
        import state_db
    except Exception:
        return False
    try:
        conn = state_db.connect()
    except Exception:
        return False
    try:
        rows = conn.execute(
            'SELECT status FROM results WHERE task_id=?', (task_id,)).fetchall()
    except Exception:
        rows = []
    finally:
        try:
            conn.close()
        except Exception:
            pass
    for r in rows:
        st = r["status"] if hasattr(r, "keys") else r[0]
        if _is_done((st or "").strip().lower()):
            return True
    return False


def _decide(res: dict) -> tuple[int, str]:
    tid = str(res.get("task_id") or "").strip()
    new_status = _norm_status(res)
    if not tid:
        return ALLOW, "no task_id — allow"
    # done 이 아니면(needs_user·failed·그 밖) 상태가 바뀌는 발행일 수 있으니 통과.
    if not _is_done(new_status):
        return ALLOW, f"status={new_status!r} not done — allow"
    # 여기부터: 이번 결과가 done. 이전이 **같은 내용의** done 이면 순수 중복.
    seen = _load_seen()
    prev = seen.get(tid)
    fp = _fingerprint(res)
    if isinstance(prev, dict):
        prev_status = prev.get("status")
        prev_fp = prev.get("fp")
        if isinstance(prev_status, str) and _is_done(prev_status):
            if prev_fp == fp:
                return DUPLICATE, f"identical done already published for {tid} (ledger fp)"
            return ALLOW, f"done content changed for {tid} — allow re-publish"
    elif isinstance(prev, str) and _is_done(prev):
        # 구 형식(지문 없음): 내용 비교 불가 → 순수 중복으로 본다(안전).
        return DUPLICATE, f"already published done for {tid} (legacy ledger)"
    if _db_has_done(tid):
        return DUPLICATE, f"already published done for {tid} (db ledger)"
    return ALLOW, f"first done for {tid} — allow"


SHORT_SUMMARY_LIMIT = 200


def _warn_thin_detail(res: dict) -> None:
    """done 인데 summary 가 짧고 detail 도 없으면 경고만 남긴다(#59, 차단하지 않음).

    기존 호출(요약만 보내던 흐름)을 깨지 않기 위해 exit code 는 바꾸지 않는다.
    상세 보고가 조용히 버려지는 사고(승관님 "디스코드는 대충")를 눈에 띄게 하는 게 목적이다.
    """
    if not _is_done(_norm_status(res)):
        return
    summary = res.get("summary") if isinstance(res.get("summary"), str) else ""
    detail = res.get("detail") if isinstance(res.get("detail"), str) else ""
    if len(summary.strip()) < SHORT_SUMMARY_LIMIT and not detail.strip():
        print(
            "publish-result WARNING: status=done but summary is short "
            f"({len(summary.strip())} chars < {SHORT_SUMMARY_LIMIT}) and no `detail` field. "
            "Put the long report in `detail` — otherwise the Discord thread only shows the "
            "short summary.",
            file=sys.stderr,
        )


def cmd_check(res: dict) -> int:
    _warn_thin_detail(res)
    code, why = _decide(res)
    if code == DUPLICATE:
        print(f"publish-result guard: SKIP duplicate — {why}", file=sys.stderr)
    else:
        print(f"publish-result guard: ALLOW — {why}", file=sys.stderr)
    return code


def cmd_commit(res: dict) -> int:
    tid = str(res.get("task_id") or "").strip()
    if not tid:
        return 0
    new_status = _norm_status(res)
    os.makedirs(STATE, exist_ok=True)
    # flock 으로 동시 commit 직렬화(read-modify-write 원자성).
    lock_path = SEEN_PATH + ".lock"
    with open(lock_path, "w") as lf:
        fcntl.flock(lf, fcntl.LOCK_EX)
        try:
            seen = _load_seen()
            seen[tid] = {"status": new_status, "fp": _fingerprint(res)}
            # 무한 성장 방지: 최근 2000개만 유지(dict 순서 = 삽입 순서).
            if len(seen) > 2000:
                for k in list(seen.keys())[: len(seen) - 2000]:
                    seen.pop(k, None)
            _save_seen(seen)
        finally:
            fcntl.flock(lf, fcntl.LOCK_UN)
    return 0


def main(argv: list[str]) -> int:
    if len(argv) < 3:
        print("usage: publish_result_guard.py <check|commit> '<json>'", file=sys.stderr)
        return 2
    action, raw = argv[1], argv[2]
    try:
        res = json.loads(raw)
    except ValueError:
        return 2
    if not isinstance(res, dict):
        return 2
    if action == "check":
        try:
            return cmd_check(res)
        except Exception as e:  # noqa: BLE001 — 게이트 오류로 정당 결과를 막지 않는다
            print(f"publish-result guard error (allow): {e!r}", file=sys.stderr)
            return ALLOW
    if action == "commit":
        try:
            return cmd_commit(res)
        except Exception as e:  # noqa: BLE001
            print(f"publish-result guard commit error (ignored): {e!r}", file=sys.stderr)
            return 0
    print(f"unknown action: {action}", file=sys.stderr)
    return 2


if __name__ == "__main__":
    sys.exit(main(sys.argv))
