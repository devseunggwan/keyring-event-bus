#!/usr/bin/env python3
"""approval_gate.py — 되돌리기 어려운 행동(머지·배포·삭제·외부 발신)의 승인 게이트.

승관님 지시(2026-12-12): "무조건 디스코드 스레드로 답변하도록" · "하네스가 답이 없는 부분이라
훅으로 디스코드 답변을 강제하세요" · "앞으로 이런 부분에서 디스코드로 안물어보면 패널티를 줄것"

말로 된 규칙은 또 어긴다. 그래서 **실행 자체를 막는다**:
  - 승인이 없으면 `check` 가 exit 2 로 실패하고, 호출한 스크립트가 진행하지 못한다.
  - 승인이 없으면 `request` 가 `q-keyring` 스레드에 결정 질문을 **자동으로 올린다**(에이전트가
    채팅으로 물을 기회를 주지 않는다).

승인은 디스코드 스레드의 답으로만 생긴다. 채팅 말은 승인이 아니다.

사용:
  approval_gate.py request <kind> <target> "<제목>" [--detail "<본문>"] [--option "라벨"] ...
  approval_gate.py check   <kind> <target>            # 0=승인됨, 2=미승인(자동으로 질문 게시)
  approval_gate.py list                                # 대기 중 승인
  approval_gate.py show    <request_id>
  approval_gate.py done    <kind> <target> [--result '...']   # 실행됨 기록
  approval_gate.py pending [--older-than-secs N]              # 승인됐는데 실행 안 된 것
  approval_gate.py run     <request_id>                        # 승인된 항목 실제 실행

kind 예: merge, deploy, delete, external-send
target 예: PR 번호, 배포 대상, 삭제 경로
"""
from __future__ import annotations

import json
import os
import sqlite3
import subprocess
import sys
import time

HERE = os.path.dirname(os.path.abspath(__file__))
ROOT = os.path.dirname(HERE)
DB = os.environ.get("APPROVAL_DB") or os.path.join(ROOT, "state", "keyring.db")
BRIDGE_STATE = os.path.join(ROOT, "state", "discord_bridge.json")
ROUTER = os.environ.get("APPROVAL_ROUTER") or os.path.join(ROOT, "scripts", "router.sh")
TTL_SECS = int(os.environ.get("APPROVAL_TTL_SECS", str(24 * 3600)))
# 같은 승인을 자동 재시도하는 최대 횟수. 브랜치 보호·리뷰 요청 변경처럼 재시도로 풀리지 않는
# 실패를 5분마다 무한 반복하지 않게 한다(2026-12-13 PR #40 실사례).
MAX_ATTEMPTS = int(os.environ.get("APPROVAL_MAX_ATTEMPTS", "3"))
IMPACT = {
    "승인": "승인하면 바로 실행합니다(되돌리려면 후속 작업이 필요합니다).",
    "보류": "실행하지 않고 대기합니다. 나중에 다시 물을 수 있습니다.",
    "지금 머지": "PR 을 머지하고 배포까지 진행합니다.",
    "머지하지 마": "머지하지 않고 열어 둡니다.",
}


# ---------------------------------------------------------------- DB
def _is_pathlike(t: str) -> bool:
    return bool(t) and (t.startswith(("~", "/")) or os.sep in t)


import re
_MERGE_TARGET_RE = re.compile(r"^PR-(\d+)(?:[-_ ].*)?$")


def norm_target(target: str) -> str:
    """같은 대상이 `~/x` 와 `/home/hatch/x` 로 다르게 들어와 별개 요청이 되던 문제를 막는다.

    이 때문에 배포 한 건에 스레드가 3개 생겼다(#100083~#100085).

    경로 대상은 **공백을 자르지 않는다**: `/tmp/release ` 와 `/tmp/release` 는 다른
    디렉터리이고, 앞의 승인으로 뒤에 배포가 통과하면 안 된다(리뷰 지적, PR #40).
    식별자(PR-37 등)만 앞뒤 공백을 정리한다.
    """
    raw = target or ""
    if not _is_pathlike(raw):
        # merge 대상은 `PR-<번호>` 하나로 고정한다. `PR-53-reuse` 처럼 뒤에 설명을 붙이면
        # merge_pr.sh 가 보는 `PR-53` 과 다른 키가 돼, 게이트가 매번 못 찾고 같은 PR 에
        # 질문을 계속 새로 올린다(2026-12-13 실사례: PR-53 승인 스레드 3개).
        m = _MERGE_TARGET_RE.match(raw.strip().upper())
        if m:
            return f"PR-{m.group(1)}"
        return raw.strip()
    try:
        return os.path.realpath(os.path.expanduser(raw))
    except Exception:
        return raw


def target_candidates(target: str) -> list[str]:
    """조회 후보 — 새 정규 표기와, 정규화 전에 저장된 기존 표기를 함께 본다.

    정규화를 켜기 전에 저장된 행(`/tmp/deploy/` 처럼 비정규 표기)을 못 찾으면
    이미 승인된 배포가 차단된다(리뷰 지적, PR #40).
    """
    raw = target or ""
    norm = norm_target(raw)
    cands = [norm]
    # 정규화 전 표기(공백은 보존, 끝 슬래시만 다름)도 같은 대상으로 본다.
    for extra in (raw, norm.rstrip("/"), norm.rstrip("/") + "/" if norm.rstrip("/") else ""):
        if extra and extra not in cands:
            cands.append(extra)
    return cands


def target_is_real(kind: str, target: str) -> bool:
    """승인 질문을 올릴 만한 실제 대상인지 본다.

    2026-12-13 사고: 테스트·임시 호출이 `/tmp/other` 같은 가짜 경로로 게이트를 부르자
    q-keyring 에 실제 승인 스레드가 5개 생겼다(승관님 "이게 뭔 배포지?"). 없는 대상을
    승인받으려 스레드를 만들지 않는다.
    """
    import re as _re
    t = (target or "").strip()
    if kind == "merge":
        return bool(_re.fullmatch(r"PR-\d+", t))
    if kind == "deploy":
        return os.path.isdir(t)
    if kind == "delete":
        return os.path.exists(t)
    return True


def executed_at_of(c: sqlite3.Connection, request_id: str):
    """승인 실행 원장의 executed_at(없으면 None). 열이 없는 옛 DB 는 None 으로 본다."""
    try:
        row = c.execute("select executed_at from approvals where request_id=?",
                        (request_id,)).fetchone()
        return row[0] if row else None
    except sqlite3.OperationalError:
        return None


def conn() -> sqlite3.Connection:
    c = sqlite3.connect(DB, timeout=15)
    c.execute("""CREATE TABLE IF NOT EXISTS approvals(
        request_id TEXT PRIMARY KEY,
        kind       TEXT NOT NULL,
        target     TEXT NOT NULL,
        title      TEXT,
        state      TEXT NOT NULL,
        decision   TEXT,
        created_at INTEGER,
        answered_at INTEGER,
        executed_at INTEGER,
        exec_result TEXT,
        attempts    INTEGER NOT NULL DEFAULT 0,
        last_error  TEXT
    )""")
    # 기존 DB(승인 원장 초기 버전)에 컬럼이 없으면 더한다 — 마이그레이션 없이도 동작.
    have = {r[1] for r in c.execute("PRAGMA table_info(approvals)")}
    for col, typ in (("executed_at", "INTEGER"), ("exec_result", "TEXT"),
                     ("attempts", "INTEGER NOT NULL DEFAULT 0"), ("last_error", "TEXT")):
        if col not in have:
            c.execute(f"ALTER TABLE approvals ADD COLUMN {col} {typ}")
    c.execute("CREATE INDEX IF NOT EXISTS ix_approvals_lookup ON approvals(kind, target, state)")
    c.commit()
    return c


def norm(s: str) -> str:
    return (s or "").strip()


# ------------------------------------------------------- bridge answers
def bridge_questions() -> dict:
    """브리지 상태의 questions — 답이 여기 'decision' 으로 착지한다.

    정본은 DB `bridge_state`(name='bridge')의 json 이다. `state/discord_bridge.json`
    파일은 2026-12-12 DB 전환 뒤 갱신이 멈춘 낡은 사본이라, 그것만 읽으면 새 답을
    영영 못 본다(실제로 PR-37 승인이 이 때문에 막혔다). DB 를 먼저 보고, DB 에 없을
    때만 파일로 떨어진다.
    """
    q: dict = {}
    try:
        c = sqlite3.connect(f"file:{DB}?mode=ro", uri=True, timeout=10)
        row = c.execute("select json from bridge_state where name='bridge'").fetchone()
        c.close()
        if row and row[0]:
            d = json.loads(row[0])
            qq = d.get("questions")
            if isinstance(qq, dict):
                q = qq
    except Exception:
        pass
    if not q:
        try:
            d = json.load(open(BRIDGE_STATE, errors="replace"))
            qq = d.get("questions")
            if isinstance(qq, dict):
                q = qq
        except Exception:
            pass
    return q


def answer_of(request_id: str) -> tuple[bool, str]:
    """(답했나, 결정문). DB questions.state 와 브리지 decision 을 함께 본다."""
    q = bridge_questions().get(request_id) or {}
    if q.get("answered"):
        return True, norm(q.get("decision"))
    try:
        c = conn()
        row = c.execute("select state from questions where request_id=?", (request_id,)).fetchone()
        c.close()
        if row and row[0] == "answered":
            return True, norm(q.get("decision"))
    except Exception:
        pass
    return False, ""


class QuestionPostError(RuntimeError):
    """질문을 스레드에 올리지 못했다. 게이트는 그대로 닫힌 채로 둔다."""


# ------------------------------------------------------------- request
def post_question(kind: str, target: str, title: str, detail: str,
                  options: list[str], task_id: str) -> str:
    """결정 질문을 q-keyring 스레드로 올린다(브리지가 게시). request_id 를 돌려준다."""
    labels = options or ["승인", "보류"]
    payload = {
        "task_id": task_id,
        "title": title,
        "why": detail,
        "facts": [f"종류: {kind}", f"대상: {target}"],
        "options": [{"label": label, "impact": IMPACT.get(label, "이 스레드의 답대로 진행합니다.")}
                    for label in labels],
        "recommended": labels[0],
        "if_no_decision": "승인 전에는 실행하지 않습니다.",
        "session": "approval-gate",
    }
    try:
        p = subprocess.run([ROUTER, "ask", json.dumps(payload, ensure_ascii=False)],
                           capture_output=True, text=True, timeout=60)
    except Exception as e:
        raise QuestionPostError(f"라우터 실행 실패: {e}")
    rid = (p.stdout or "").strip().splitlines()[-1] if p.stdout else ""
    if p.returncode != 0 or not rid:
        raise QuestionPostError(f"질문 발행 실패 rc={p.returncode} {(p.stderr or '')[:300]}")
    return rid


def do_request(kind: str, target: str, title: str, detail: str, options: list[str]) -> int:
    raw_target = target
    target = norm_target(target)
    cands = target_candidates(raw_target)
    marks = ",".join("?" for _ in cands)
    c = conn()
    row = c.execute(f"select request_id, state from approvals where kind=? and target in ({marks}) "
                    f"order by created_at desc limit 1", (kind, *cands)).fetchone()
    if row and row[1] == "open":
        ok, ans = answer_of(row[0])
        if ok:
            c.execute("update approvals set state='answered', decision=?, answered_at=? "
                      "where request_id=?", (ans, int(time.time()), row[0]))
            c.commit()
            c.close()
            print(json.dumps({"request_id": row[0], "state": "answered", "decision": ans},
                             ensure_ascii=False))
            return 0
        print(json.dumps({"request_id": row[0], "state": "open",
                          "note": "이미 디스코드 스레드에 올라가 있어 다시 올리지 않았다"},
                         ensure_ascii=False))
        c.close()
        return 0
    if not target_is_real(kind, target):
        c.close()
        print(json.dumps({"request_id": None, "state": "unposted",
                          "note": f"대상이 실제로 있지 않아 승인 질문을 올리지 않는다: {target}"},
                         ensure_ascii=False))
        return 2
    task_id = f"approval-{kind}-{target}-{int(time.time())}"
    try:
        rid = post_question(kind, target, title, detail, options, task_id)
    except QuestionPostError as e:
        c.close()
        print(json.dumps({"request_id": None, "state": "unposted", "error": str(e),
                          "note": "질문을 올리지 못했다. 승인은 없다 — 실행하지 않는다"},
                         ensure_ascii=False))
        return 2
    c.execute("insert or replace into approvals(request_id,kind,target,title,state,created_at) "
              "values(?,?,?,?, 'open', ?)", (rid, kind, target, title, int(time.time())))
    c.commit()
    c.close()
    print(json.dumps({"request_id": rid, "state": "open",
                      "note": "q-keyring 스레드에 결정 질문을 올렸다"}, ensure_ascii=False))
    return 0


def ledger_executed(request_id: str) -> bool:
    """그 승인이 이미 실행됐는가(원장 기준). 재사용 판단에서 실행분을 걸러낸다."""
    try:
        c = conn()
        row = c.execute("select executed_at from approvals where request_id=?",
                        (request_id,)).fetchone()
        c.close()
        return bool(row and row[0] is not None)
    except Exception:
        return False


def find_unledgered_answer(kind: str, target: str) -> tuple[str, str] | None:
    """원장(approvals)에 행이 없는데 브리지에는 이미 올라간 승인 질문이 있고 답까지 온 경우.

    `router.sh ask` 로 직접 올린 질문은 approvals 에 기록되지 않는다. 그 상태에서 게이트가
    check 를 부르면 같은 건에 질문을 또 올려 중복 스레드가 생긴다(2026-12-13 실사례).
    task_id 규약 `approval-<kind>-<target>-<ts>` 로 같은 대상을 찾아 그 답을 쓴다.
    """
    prefix = f"approval-{kind}-"
    cands = set(target_candidates(norm_target(target)))
    for rid, q in (bridge_questions() or {}).items():
        if not rid.startswith(prefix):
            continue
        body = rid[len(prefix):]
        if "-" not in body:
            continue
        raw = body.rsplit("-", 1)[0]
        if norm_target(raw) not in cands:
            continue
        # **이미 실행된 승인은 재사용하지 않는다.** 이 검사가 없으면 실행 완료된 답을 다시
        # 채택해, 어제 승인 하나로 오늘 실행이 통과하던 구멍(PR #50)이 되살아난다.
        if ledger_executed(rid):
            continue
        # 브리지 항목은 `answered` 플래그 없이 decision 만 착지하는 경우가 많다
        # (실제 DB: state=None, decision="승인"). decision 이 있으면 답으로 본다.
        ans = norm(q.get("decision"))
        if ans:
            return rid, ans
        ok, ans = answer_of(rid)
        if ok and ans:
            return rid, ans
    return None


# --------------------------------------------------------------- check
def do_check(kind: str, target: str) -> int:
    target = norm_target(target)
    cands = target_candidates(target)
    marks = ",".join("?" for _ in cands)
    c = conn()
    rows = c.execute(f"select request_id, state, created_at, decision from approvals "
                     f"where kind=? and target in ({marks}) order by "
                     f"case state when 'answered' then 0 else 1 end, created_at desc",
                     (kind, *cands)).fetchall()
    for rid, state, created, stored in rows:
        # 취소·만료된 승인은 브리지에 옛 답이 남아 있어도 되살리지 않는다.
        if state in ("cancelled", "expired"):
            continue
        # 표에 이미 승인으로 기록된 건은 브리지 상태가 정리돼도 인정한다.
        # 단, **이미 실행된 승인은 다시 쓰지 않는다.** 대상 문자열만 같으면 승인이 무기한
        # 유효해져, 어제 승인 하나로 오늘 배포가 새 승인 없이 통과했다(2026-12-13 발견).
        if state == "answered" and (stored or "").strip():
            if executed_at_of(c, rid) is not None:
                continue  # 실행 완료된 승인 — 다음 후보를 본다
            # 승인도 무기한 유효하지 않다. 질문을 만든 지 TTL 을 넘긴 답은 그 시점의 의사로 보고
            # 만료 처리한다. 하루 전 배포 승인이 오늘 배포를 통과시킨 사례(2026-12-13)의 구멍.
            if created and (time.time() - created) > TTL_SECS:
                c.execute("update approvals set state='expired' where request_id=?", (rid,))
                c.commit()
                continue
            c.close()
            print(json.dumps({"approved": True, "request_id": rid, "decision": stored},
                             ensure_ascii=False))
            return 0
        # 답이 왔는지는 나이와 무관하게 먼저 본다. 오래된 질문에 뒤늦게 답이 와도 승인은 승인이다.
        # 다만 이미 실행된 승인은 재사용하지 않는다(같은 이유).
        ok, ans = answer_of(rid)
        if ok and ans and executed_at_of(c, rid) is None:
            c.execute("update approvals set state='answered', decision=?, answered_at=? "
                      "where request_id=?", (ans, int(time.time()), rid))
            c.commit()
            c.close()
            print(json.dumps({"approved": True, "request_id": rid, "decision": ans},
                             ensure_ascii=False))
            return 0
        if state == "open" and (time.time() - (created or 0)) < TTL_SECS:
            c.close()
            # 아직 답이 없다 → 실행하지 않는다. 질문은 이미 스레드에 있다.
            print(json.dumps({"approved": False, "request_id": rid, "state": "open",
                              "note": "디스코드 스레드의 답을 기다리는 중 — 실행하지 않는다"},
                             ensure_ascii=False))
            return 2
    # 원장에 행이 없어도 브리지에 이미 답이 온 같은 대상 질문이 있으면 그 답으로 승인한다
    # (중복 스레드 방지). 원장에도 그 사실을 남겨 이후 조회가 같은 답을 보게 한다.
    reused = find_unledgered_answer(kind, target)
    if reused:
        rid, ans = reused
        c.execute("insert or replace into approvals(request_id,kind,target,title,state,decision,"
                  "created_at,answered_at) values(?,?,?,?, 'answered', ?, ?, ?)",
                  (rid, kind, target, "(기존 스레드 답 재사용)", ans, int(time.time()), int(time.time())))
        c.commit()
        c.close()
        print(json.dumps({"approved": True, "request_id": rid, "decision": ans,
                          "note": "원장에 없던 기존 질문의 답을 재사용했다(중복 질문 방지)"},
                         ensure_ascii=False))
        return 0
    c.close()
    if not target_is_real(kind, target):
        print(json.dumps({"approved": False, "request_id": None, "state": "unposted",
                          "note": f"대상이 실제로 있지 않아 승인 질문을 올리지 않는다: {target}"},
                         ensure_ascii=False))
        return 2
    # 승인 이력이 아예 없다 → 질문을 자동으로 올리고 막는다.
    title = f"{kind} 승인 요청 — {target}"
    detail = ("이 행동은 되돌리기 어렵습니다. 승인은 이 스레드의 답으로만 인정됩니다. "
              "채팅으로 물은 답은 승인이 아닙니다.")
    try:
        rid = post_question(kind, target, title, detail, ["승인", "보류"],
                            f"approval-{kind}-{target}-{int(time.time())}")
        note = "승인 기록이 없어 질문을 새로 올리고 실행을 막았다"
        state = "open"
    except QuestionPostError as e:
        # 질문을 못 올려도 게이트는 닫힌 채로 둔다. 승인 없는 실행이 더 나쁘다.
        rid = f"unposted-{kind}-{target}-{int(time.time())}"
        note = f"승인 기록이 없고 질문 발행도 실패했다({e}). 실행하지 않는다"
        state = "unposted"
    c = conn()
    c.execute("insert or replace into approvals(request_id,kind,target,title,state,created_at) "
              "values(?,?,?,?, ?, ?)", (rid, kind, target, title, state, int(time.time())))
    c.commit()
    c.close()
    print(json.dumps({"approved": False, "request_id": rid, "state": state, "note": note},
                     ensure_ascii=False))
    return 2


# ------------------------------------------------------- execution ledger
# 승인은 디스코드 답으로 생기지만, **그 승인이 실제로 실행됐는지**는 아무도 안 남겼다.
# 2026-12-12 실사고: PR #36·#39·#41 승인이 11:5x 에 착지했는데 실행 흔적이 없어
# 12시간 동안 open 인 채로 멈춰 있었다(감시 훅이 낡은 파일을 읽어 못 깨움).
# 그래서 승인 표에 실행 기록(executed_at·exec_result)을 남기고, 실행 안 된 승인을
# 크론이 훑어 대신 실행한다. 대화 컨텍스트가 날아가도 승인된 일은 굴러간다.

def mark_executed(kind: str, target: str, result: str) -> int:
    """가장 최근에 승인된 그 대상의 승인을 '실행됨'으로 기록한다."""
    cands = target_candidates(target)
    marks = ",".join("?" for _ in cands)
    c = conn()
    row = c.execute(f"select request_id from approvals where kind=? and target in ({marks}) "
                    f"and state='answered' and executed_at is null "
                    f"order by answered_at desc, created_at desc limit 1",
                    (kind, *cands)).fetchone()
    if not row:
        c.close()
        print(json.dumps({"marked": False, "note": "실행 기록할 승인이 없다"}, ensure_ascii=False))
        return 0
    c.execute("update approvals set executed_at=?, exec_result=? where request_id=?",
              (int(time.time()), result[:2000], row[0]))
    c.commit(); c.close()
    print(json.dumps({"marked": True, "request_id": row[0]}, ensure_ascii=False))
    return 0


def pending_executions(older_than_secs: int = 0) -> list[dict]:
    """승인은 났는데 실행 기록이 없는 항목(오래된 것부터)."""
    c = conn()
    cutoff = int(time.time()) - older_than_secs
    rows = c.execute(
        "select request_id, kind, target, title, decision, answered_at, "
        "coalesce(attempts,0), last_error from approvals "
        "where state='answered' and executed_at is null "
        "and (answered_at is null or answered_at <= ?) order by answered_at",
        (cutoff,)).fetchall()
    c.close()
    return [{"request_id": r[0], "kind": r[1], "target": r[2], "title": r[3],
             "decision": r[4], "answered_at": r[5], "attempts": r[6],
             "last_error": r[7],
             "age_min": round((time.time() - (r[5] or 0)) / 60, 1)} for r in rows]


def do_pending(older_than_secs: int) -> int:
    items = pending_executions(older_than_secs)
    print(json.dumps({"pending": items, "count": len(items)}, ensure_ascii=False, indent=1))
    return 0


# 실행기가 아는 종류만 실행한다. 모르는 kind/target 은 건드리지 않고 보고만 한다.
EXECUTABLE = {"merge": r"^PR-\d+$", "deploy": r"^(/|~)"}


DEPLOY_WORDS = ("deploy", "배포")


def decision_grants_deploy(decision: str) -> bool:
    """유저 답이 배포까지 포함하는가("Merge and deploy" · "머지하고 배포" 등)."""
    d = (decision or "").lower()
    return any(w in d for w in DEPLOY_WORDS)


def inherit_deploy_approval(merge_rid: str, decision: str, deploy_target: str) -> str | None:
    """머지 승인 답이 배포를 포함하면, 같은 결정을 배포 승인으로 승계한다.

    왜: 유저가 "Merge and deploy" 라고 한 번 답했는데 배포 게이트가 별도 승인만 찾아
    같은 건을 두 번 묻는다(2026-12-13 실사례). 승인 범위를 넓히는 게 아니라, 이미 내린
    결정을 그 결정이 가리키는 다음 단계에 그대로 옮기는 것이다.
    """
    if not decision_grants_deploy(decision):
        return None
    now = int(time.time())
    rid = f"approval-deploy-{deploy_target}-{now}"
    c = conn()
    try:
        # 같은 대상에 아직 살아 있는 배포 승인이 있으면 만들지 않는다.
        alive = c.execute(
            "select request_id from approvals where kind='deploy' and target=? "
            "and state in ('answered','open') and executed_at is null",
            (deploy_target,)).fetchone()
        if alive:
            c.close()
            return alive[0]
        c.execute(
            "insert or ignore into approvals(request_id,kind,target,title,state,decision,"
            "created_at,answered_at) values(?,?,?,?,?,?,?,?)",
            (rid, "deploy", deploy_target,
             f"deploy 승인 — 머지 승인 {merge_rid} 의 결정을 승계", "answered",
             f"{decision} (inherited from {merge_rid})", now, now))
        c.commit()
    except Exception:
        pass
    finally:
        c.close()
    return rid


def do_run(request_id: str) -> int:
    """승인된 항목 하나를 실제로 실행하고 결과를 기록한다.

    merge → merge_pr.sh <번호>   (그 스크립트가 게이트를 다시 확인한다)
    deploy → deploy.sh --repo <격리클론> --target <경로>
    그 밖의 kind(delete·external-send)는 자동 실행하지 않는다 — 되돌릴 수 없어서
    사람이 그 자리에서 봐야 한다. pending 으로 남겨 사람이 처리한다.
    """
    import re
    c = conn()
    row = c.execute("select kind, target, state, decision from approvals where request_id=?",
                    (request_id,)).fetchone()
    c.close()
    if not row:
        print(json.dumps({"ran": False, "error": "없는 승인"}, ensure_ascii=False)); return 1
    kind, target, state, decision = row
    if state != "answered":
        print(json.dumps({"ran": False, "error": f"아직 승인 아님(state={state})"}, ensure_ascii=False)); return 1
    # 재시도 한도: 브랜치 보호·리뷰 요청 변경처럼 재시도로 안 풀리는 실패를 무한 반복하지 않는다.
    c = conn()
    att = c.execute("select coalesce(attempts,0) from approvals where request_id=?",
                    (request_id,)).fetchone()
    c.close()
    attempts = (att[0] if att else 0)
    if attempts >= MAX_ATTEMPTS:
        print(json.dumps({"ran": False, "exhausted": True,
                          "note": f"{MAX_ATTEMPTS}회 실패 — 자동 재시도 중단, 사람이 처리해야 한다",
                          "kind": kind, "target": target}, ensure_ascii=False))
        return 0
    pat = EXECUTABLE.get(kind)
    if not pat or not re.match(pat, target or ""):
        print(json.dumps({"ran": False, "skipped": True,
                          "note": f"{kind}/{target} 는 자동 실행 대상이 아니다 — 사람이 처리"},
                         ensure_ascii=False))
        return 0
    if kind == "merge":
        pr = target.split("-", 1)[1]
        cmd = [os.path.join(ROOT, "scripts", "merge_pr.sh"), pr]
    else:
        cmd = [os.path.join(ROOT, "scripts", "deploy.sh"),
               "--repo", os.environ.get("KEYRING_REPO_DIR", os.path.expanduser("~/workspace/pr-result-parent-channel")),
               "--target", os.path.expanduser(target)]
    try:
        p = subprocess.run(cmd, capture_output=True, text=True, timeout=1800)
        out = ((p.stdout or "") + (p.stderr or "")).strip()
        ok = p.returncode == 0 and "merged: True" in out if kind == "merge" else p.returncode == 0
    except Exception as e:
        ok, out = False, f"실행 실패: {e}"
    # 머지 답이 "배포까지"를 포함하면, 같은 결정을 배포 승인으로 승계해 바로 배포한다.
    # (같은 건을 두 번 묻지 않는다 — 2026-12-13 실사례)
    if ok and kind == "merge":
        dep_target = os.path.realpath(os.path.expanduser(
            os.environ.get("KEYRING_DEPLOY_TARGET", "~/workspace/orchestrator")))
        dep_rid = inherit_deploy_approval(request_id, decision, dep_target)
        if dep_rid:
            dep_cmd = [os.path.join(ROOT, "scripts", "deploy.sh"),
                       "--repo", os.environ.get("KEYRING_REPO_DIR",
                                                os.path.expanduser("~/workspace/pr-result-parent-channel")),
                       "--target", dep_target]
            try:
                dp = subprocess.run(dep_cmd, capture_output=True, text=True, timeout=1800)
                dout = ((dp.stdout or "") + (dp.stderr or "")).strip()
                dok = dp.returncode == 0
            except Exception as e:
                dout, dok = f"배포 실행 실패: {e}", False
            dc = conn()
            if dok:
                dc.execute("update approvals set executed_at=?, exec_result=? where request_id=?",
                           (int(time.time()), dout[-2000:], dep_rid))
            else:
                dc.execute("update approvals set exec_result=?, attempts=coalesce(attempts,0)+1, "
                           "last_error=? where request_id=?",
                           ("배포 실패: " + dout[-1800:], dout[-500:], dep_rid))
            dc.commit(); dc.close()
            out = out + f"\n--- deploy({dep_rid}): {'OK' if dok else 'FAIL'} ---\n" + dout[-600:]
            ok = ok and dok
    c = conn()
    if ok:
        c.execute("update approvals set executed_at=?, exec_result=? where request_id=?",
                  (int(time.time()), out[-2000:], request_id))
    else:
        c.execute("update approvals set exec_result=?, attempts=coalesce(attempts,0)+1, "
                  "last_error=? where request_id=?",
                  ("실패(" + str(attempts + 1) + "/" + str(MAX_ATTEMPTS) + "): " + out[-1800:],
                   out[-500:], request_id))
    c.commit(); c.close()
    print(json.dumps({"ran": True, "ok": ok, "kind": kind, "target": target,
                      "attempt": attempts + 1, "max_attempts": MAX_ATTEMPTS,
                      "exhausted": (not ok) and (attempts + 1 >= MAX_ATTEMPTS),
                      "output": out[-800:]}, ensure_ascii=False))
    return 0 if ok else 1


# ---------------------------------------------------------------- misc
def do_list() -> int:
    c = conn()
    rows = c.execute("select request_id,kind,target,title,state,created_at,decision,executed_at "
                     "from approvals order by created_at desc limit 40").fetchall()
    c.close()
    out = []
    for rid, kind, target, title, state, created, decision, executed in rows:
        if state == "open":
            ok, ans = answer_of(rid)
            if ok and ans:
                state, decision = "answered", ans
        out.append({"request_id": rid, "kind": kind, "target": target, "title": title,
                    "state": state, "decision": decision,
                    "executed": bool(executed),
                    "age_min": round((time.time() - (created or 0)) / 60, 1)})
    print(json.dumps({"approvals": out}, ensure_ascii=False, indent=1))
    return 0


def main() -> int:
    if len(sys.argv) < 2:
        print(__doc__)
        return 1
    cmd = sys.argv[1]
    if cmd == "list":
        return do_list()
    if cmd == "request":
        if len(sys.argv) < 5:
            print("usage: approval_gate.py request <kind> <target> <title> [--detail ...] [--option ...]")
            return 1
        kind, target, title = sys.argv[2], sys.argv[3], sys.argv[4]
        detail, options = "", []
        args = sys.argv[5:]
        i = 0
        while i < len(args):
            if args[i] == "--detail" and i + 1 < len(args):
                detail = args[i + 1]
                i += 2
            elif args[i] == "--option" and i + 1 < len(args):
                options.append(args[i + 1])
                i += 2
            else:
                i += 1
        return do_request(kind, target, title, detail, options)
    if cmd == "check":
        if len(sys.argv) < 4:
            print("usage: approval_gate.py check <kind> <target>")
            return 1
        return do_check(sys.argv[2], sys.argv[3])
    if cmd == "show":
        return do_list()
    if cmd == "done":
        if len(sys.argv) < 4:
            print("usage: approval_gate.py done <kind> <target> [--result '...']")
            return 1
        res = ""
        if "--result" in sys.argv:
            i = sys.argv.index("--result")
            res = sys.argv[i + 1] if i + 1 < len(sys.argv) else ""
        return mark_executed(sys.argv[2], sys.argv[3], res)
    if cmd == "pending":
        secs = 0
        if "--older-than-secs" in sys.argv:
            i = sys.argv.index("--older-than-secs")
            secs = int(sys.argv[i + 1])
        return do_pending(secs)
    if cmd == "note":
        if len(sys.argv) < 3:
            print("usage: approval_gate.py note <request_id> [--append '<text>']")
            return 1
        txt = ""
        if "--append" in sys.argv:
            i = sys.argv.index("--append")
            txt = sys.argv[i + 1] if i + 1 < len(sys.argv) else ""
        c = conn()
        row = c.execute("select last_error from approvals where request_id=?",
                        (sys.argv[2],)).fetchone()
        if not row:
            c.close()
            print(json.dumps({"noted": False, "error": "없는 승인"}, ensure_ascii=False)); return 1
        prev = row[0] or ""
        new = (prev + (" | " if prev else "") + txt)[:2000]
        c.execute("update approvals set last_error=? where request_id=?", (new, sys.argv[2]))
        c.commit(); c.close()
        print(json.dumps({"noted": True, "last_error": new}, ensure_ascii=False))
        return 0
    if cmd == "run":
        if len(sys.argv) < 3:
            print("usage: approval_gate.py run <request_id>")
            return 1
        return do_run(sys.argv[2])
    print(__doc__)
    return 1


if __name__ == "__main__":
    sys.exit(main())
