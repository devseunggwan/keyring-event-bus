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
DB = os.path.join(ROOT, "state", "keyring.db")
BRIDGE_STATE = os.path.join(ROOT, "state", "discord_bridge.json")
ROUTER = os.environ.get("APPROVAL_ROUTER") or os.path.join(ROOT, "scripts", "router.sh")
TTL_SECS = int(os.environ.get("APPROVAL_TTL_SECS", str(24 * 3600)))
IMPACT = {
    "승인": "승인하면 바로 실행합니다(되돌리려면 후속 작업이 필요합니다).",
    "보류": "실행하지 않고 대기합니다. 나중에 다시 물을 수 있습니다.",
    "지금 머지": "PR 을 머지하고 배포까지 진행합니다.",
    "머지하지 마": "머지하지 않고 열어 둡니다.",
}


# ---------------------------------------------------------------- DB
def _is_pathlike(t: str) -> bool:
    return bool(t) and (t.startswith(("~", "/")) or os.sep in t)


def norm_target(target: str) -> str:
    """같은 대상이 `~/x` 와 `/home/hatch/x` 로 다르게 들어와 별개 요청이 되던 문제를 막는다.

    이 때문에 배포 한 건에 스레드가 3개 생겼다(#100083~#100085).

    경로 대상은 **공백을 자르지 않는다**: `/tmp/release ` 와 `/tmp/release` 는 다른
    디렉터리이고, 앞의 승인으로 뒤에 배포가 통과하면 안 된다(리뷰 지적, PR #40).
    식별자(PR-37 등)만 앞뒤 공백을 정리한다.
    """
    raw = target or ""
    if not _is_pathlike(raw):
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
        answered_at INTEGER
    )""")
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
        "options": [{"label": l, "impact": IMPACT.get(l, "이 스레드의 답대로 진행합니다.")}
                    for l in labels],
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
            c.commit(); c.close()
            print(json.dumps({"request_id": row[0], "state": "answered", "decision": ans},
                             ensure_ascii=False))
            return 0
        print(json.dumps({"request_id": row[0], "state": "open",
                          "note": "이미 디스코드 스레드에 올라가 있어 다시 올리지 않았다"},
                         ensure_ascii=False))
        c.close()
        return 0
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
    c.commit(); c.close()
    print(json.dumps({"request_id": rid, "state": "open",
                      "note": "q-keyring 스레드에 결정 질문을 올렸다"}, ensure_ascii=False))
    return 0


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
        # 표에 이미 승인으로 기록된 건은 브리지 상태가 정리돼도 인정한다.
        if state == "answered" and (stored or "").strip():
            c.close()
            print(json.dumps({"approved": True, "request_id": rid, "decision": stored},
                             ensure_ascii=False))
            return 0
        # 답이 왔는지는 나이와 무관하게 먼저 본다. 오래된 질문에 뒤늦게 답이 와도 승인은 승인이다.
        ok, ans = answer_of(rid)
        if ok and ans:
            c.execute("update approvals set state='answered', decision=?, answered_at=? "
                      "where request_id=?", (ans, int(time.time()), rid))
            c.commit(); c.close()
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
    c.close()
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
    c.commit(); c.close()
    print(json.dumps({"approved": False, "request_id": rid, "state": state, "note": note},
                     ensure_ascii=False))
    return 2


# ---------------------------------------------------------------- misc
def do_list() -> int:
    c = conn()
    rows = c.execute("select request_id,kind,target,title,state,created_at,decision from approvals "
                     "order by created_at desc limit 40").fetchall()
    c.close()
    out = []
    for rid, kind, target, title, state, created, decision in rows:
        if state == "open":
            ok, ans = answer_of(rid)
            if ok and ans:
                state, decision = "answered", ans
        out.append({"request_id": rid, "kind": kind, "target": target, "title": title,
                    "state": state, "decision": decision,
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
                detail = args[i + 1]; i += 2
            elif args[i] == "--option" and i + 1 < len(args):
                options.append(args[i + 1]); i += 2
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
    print(__doc__)
    return 1


if __name__ == "__main__":
    sys.exit(main())
