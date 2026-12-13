#!/usr/bin/env python3
"""approval_gate · approval_watch 회귀 — 승인 없이는 실행되지 않는다."""
import json
import os
import shutil
import sqlite3
import subprocess
import sys
import tempfile

HERE = os.path.dirname(os.path.abspath(__file__))
SCRIPTS = os.path.join(os.path.dirname(HERE), "scripts")
fails = []


def check(name, cond, detail=""):
    print(("PASS " if cond else "FAIL ") + name + (f"  {detail}" if not cond else ""))
    if not cond:
        fails.append(name)


def make_tree():
    root = tempfile.mkdtemp(prefix="apv-")
    os.makedirs(os.path.join(root, "state"))
    # 라이브 DB 를 복사하지 않는다(운영 상태에 의존하면 테스트가 흔들린다). 빈 DB 로 시작한다.
    sqlite3.connect(os.path.join(root, "state", "keyring.db")).close()
    for f in ("approval_gate.py", "approval_watch.py"):
        src = open(os.path.join(SCRIPTS, f)).read()
        src = src.replace('ROOT = os.path.dirname(HERE)', f'ROOT = "{root}"')
        open(os.path.join(root, f), "w").write(src)
    return root


def run(root, script, *args):
    p = subprocess.run([sys.executable, os.path.join(root, script), *args],
                       capture_output=True, text=True, timeout=60)
    return p.returncode, p.stdout.strip(), p.stderr.strip()


# 1) 승인 이력이 없으면 check 는 2 로 막는다
root = make_tree()
c = sqlite3.connect(os.path.join(root, "state", "keyring.db"))
c.execute("""CREATE TABLE IF NOT EXISTS approvals(
    request_id TEXT PRIMARY KEY, kind TEXT NOT NULL, target TEXT NOT NULL,
    title TEXT, state TEXT NOT NULL, decision TEXT,
    created_at INTEGER, answered_at INTEGER)""")
c.execute("delete from approvals")
c.commit()
c.close()
rc, out, err = run(root, "approval_gate.py", "check", "merge", "PR-999")
check("미승인은 exit 2 로 차단", rc == 2, f"rc={rc} out={out[:200]}")
check("차단 시 approved=false", '"approved": false' in out.replace("'", '"'), out[:200])

# 2) 승인 전에는 질문을 한 번만 올린다(중복 게시 방지)
n_before = None
c = sqlite3.connect(os.path.join(root, "state", "keyring.db"))
n_before = c.execute("select count(*) from approvals where kind='merge' and target='PR-999'").fetchone()[0]
c.close()
check("질문 1건만 등록", n_before == 1, f"n={n_before}")

# 3) 디스코드 답이 착지하면 승인으로 넘어간다
rid = None
c = sqlite3.connect(os.path.join(root, "state", "keyring.db"))
rid = c.execute("select request_id from approvals where target='PR-999'").fetchone()[0]
c.close()
json.dump({"questions": {rid: {"answered": True, "decision": "승인"}}},
          open(os.path.join(root, "state", "discord_bridge.json"), "w"))
rc, out, err = run(root, "approval_gate.py", "check", "merge", "PR-999")
check("디스코드 답이 오면 승인", rc == 0 and '"approved": true' in out.replace("'", '"'), f"rc={rc} {out[:200]}")

# 4) watch 는 답이 없으면 silent, 있으면 wake
root2 = make_tree()
c = sqlite3.connect(os.path.join(root2, "state", "keyring.db"))
c.execute("""CREATE TABLE IF NOT EXISTS approvals(
    request_id TEXT PRIMARY KEY, kind TEXT NOT NULL, target TEXT NOT NULL,
    title TEXT, state TEXT NOT NULL, decision TEXT,
    created_at INTEGER, answered_at INTEGER)""")
c.execute("delete from approvals")
c.execute("insert into approvals(request_id,kind,target,title,state,created_at) "
          "values('R1','deploy','/tmp/t','t','open',0)")
c.commit()
c.close()
json.dump({"questions": {}}, open(os.path.join(root2, "state", "discord_bridge.json"), "w"))
rc, out, _ = run(root2, "approval_watch.py")
check("답 없으면 silent", '"decision": "silent"' in out, out[:200])
json.dump({"questions": {"R1": {"answered": True, "decision": "승인"}}},
          open(os.path.join(root2, "state", "discord_bridge.json"), "w"))
rc, out, _ = run(root2, "approval_watch.py")
check("답 오면 wake", '"decision": "wake"' in out, out[:200])
check("wake payload 에 승인 항목", '"approvals"' in out and "R1" in out, out[:300])
rc, out, _ = run(root2, "approval_watch.py")
check("한 번 처리한 승인은 다시 깨우지 않는다", '"decision": "silent"' in out, out[:200])

# 5) 오래된 질문에 뒤늦게 온 답도 승인이다
root3 = make_tree()
c = sqlite3.connect(os.path.join(root3, "state", "keyring.db"))
c.execute("""CREATE TABLE IF NOT EXISTS approvals(
    request_id TEXT PRIMARY KEY, kind TEXT NOT NULL, target TEXT NOT NULL,
    title TEXT, state TEXT NOT NULL, decision TEXT,
    created_at INTEGER, answered_at INTEGER)""")
c.execute("delete from approvals")
c.execute("insert into approvals(request_id,kind,target,title,state,created_at) "
          "values('OLD','merge','PR-OLD','t','open',1)")
c.commit()
c.close()
json.dump({"questions": {"OLD": {"answered": True, "decision": "승인"}}},
          open(os.path.join(root3, "state", "discord_bridge.json"), "w"))
rc, out, _ = run(root3, "approval_gate.py", "check", "merge", "PR-OLD")
check("오래된 질문의 늦은 답도 승인", rc == 0 and '"approved": true' in out.replace("'", '"'), f"rc={rc} {out[:200]}")


# 6) 브리지 답의 정본은 DB bridge_state — 낡은 JSON 파일만 있으면 못 본다(PR-37 회귀)
root4 = make_tree()
c = sqlite3.connect(os.path.join(root4, "state", "keyring.db"))
c.execute("""CREATE TABLE IF NOT EXISTS bridge_state(
    name TEXT PRIMARY KEY, json TEXT NOT NULL, updated_at INTEGER)""")
c.execute("""CREATE TABLE IF NOT EXISTS approvals(
    request_id TEXT PRIMARY KEY, kind TEXT NOT NULL, target TEXT NOT NULL,
    title TEXT, state TEXT NOT NULL, decision TEXT,
    created_at INTEGER, answered_at INTEGER)""")
c.execute("insert or replace into approvals(request_id,kind,target,title,state,created_at) "
          "values('DBQ','merge','PR-DB','t','open',0)")
c.execute("insert or replace into bridge_state(name,json,updated_at) values('bridge',?,0)",
          (json.dumps({"questions": {"DBQ": {"answered": True, "decision": "승인"}}}),))
c.commit()
c.close()
# 낡은 파일 사본에는 이 질문이 없다
json.dump({"questions": {}}, open(os.path.join(root4, "state", "discord_bridge.json"), "w"))
rc, out, _ = run(root4, "approval_gate.py", "check", "merge", "PR-DB")
check("DB bridge_state 의 답을 읽는다(낡은 JSON 무시)", rc == 0 and '"approved": true' in out.replace("'", '"'), f"rc={rc} {out[:200]}")

# 7) 표에 기록된 승인은 브리지 상태가 비어도 인정한다
root5 = make_tree()
c = sqlite3.connect(os.path.join(root5, "state", "keyring.db"))
c.execute("""CREATE TABLE IF NOT EXISTS approvals(
    request_id TEXT PRIMARY KEY, kind TEXT NOT NULL, target TEXT NOT NULL,
    title TEXT, state TEXT NOT NULL, decision TEXT,
    created_at INTEGER, answered_at INTEGER)""")
c.execute("insert or replace into approvals(request_id,kind,target,title,state,decision,created_at) "
          "values('DONE','deploy','/tmp/t','t','answered','승인',0)")
c.commit()
c.close()
json.dump({"questions": {}}, open(os.path.join(root5, "state", "discord_bridge.json"), "w"))
rc, out, _ = run(root5, "approval_gate.py", "check", "deploy", "/tmp/t")
check("기록된 승인은 유지된다", rc == 0 and '"approved": true' in out.replace("'", '"'), f"rc={rc} {out[:200]}")


# 7) 존재하지 않는 대상으로는 승인 질문을 올리지 않는다(/tmp/other 사고 회귀)
root7 = make_tree()
c = sqlite3.connect(os.path.join(root7, "state", "keyring.db"))
c.execute("""CREATE TABLE IF NOT EXISTS approvals(
    request_id TEXT PRIMARY KEY, kind TEXT NOT NULL, target TEXT NOT NULL,
    title TEXT, state TEXT NOT NULL, decision TEXT,
    created_at INTEGER, answered_at INTEGER, executed_at INTEGER, exec_result TEXT)""")
c.execute("delete from approvals")
c.commit()
c.close()
rc, out, _ = run(root7, "approval_gate.py", "check", "deploy", "/tmp/definitely-not-a-real-dir")
check("없는 배포 대상은 질문을 올리지 않고 막는다", rc == 2 and "unposted" in out, f"rc={rc} {out[:200]}")
c = sqlite3.connect(os.path.join(root7, "state", "keyring.db"))
n = c.execute("select count(*) from approvals").fetchone()[0]
c.close()
check("없는 대상은 승인 행도 만들지 않는다", n == 0, f"n={n}")

# 8) 이미 실행된 승인은 다시 쓰지 않는다(무기한 재사용 구멍 회귀)
root8 = make_tree()
c = sqlite3.connect(os.path.join(root8, "state", "keyring.db"))
c.execute("""CREATE TABLE IF NOT EXISTS approvals(
    request_id TEXT PRIMARY KEY, kind TEXT NOT NULL, target TEXT NOT NULL,
    title TEXT, state TEXT NOT NULL, decision TEXT,
    created_at INTEGER, answered_at INTEGER, executed_at INTEGER, exec_result TEXT)""")
c.execute("insert or replace into approvals(request_id,kind,target,title,state,decision,created_at,answered_at,executed_at) "
          "values('USED','deploy','/tmp','t','answered','승인',0,0,1)")
c.commit()
c.close()
json.dump({"questions": {}}, open(os.path.join(root8, "state", "discord_bridge.json"), "w"))
rc, out, _ = run(root8, "approval_gate.py", "check", "deploy", "/tmp")
check("실행된 승인은 재사용되지 않는다", rc == 2 and '"approved": false' in out.replace("'", '"'), f"rc={rc} {out[:200]}")


# 9) 같은 대상이 `~/x` 와 절대경로로 와도 같은 요청으로 본다(배포 스레드 3개 사고 회귀)
root9 = make_tree()
tgt = os.path.join(root9, "orch")
os.makedirs(tgt, exist_ok=True)
c = sqlite3.connect(os.path.join(root9, "state", "keyring.db"))
c.execute("""CREATE TABLE IF NOT EXISTS approvals(
    request_id TEXT PRIMARY KEY, kind TEXT NOT NULL, target TEXT NOT NULL,
    title TEXT, state TEXT NOT NULL, decision TEXT,
    created_at INTEGER, answered_at INTEGER, executed_at INTEGER, exec_result TEXT)""")
c.execute("insert or replace into approvals(request_id,kind,target,title,state,decision,created_at) "
          "values('SAME','deploy',?,'t','answered','승인',0)", (os.path.realpath(tgt),))
c.commit(); c.close()
json.dump({"questions": {}}, open(os.path.join(root9, "state", "discord_bridge.json"), "w"))
rc, out, _ = run(root9, "approval_gate.py", "check", "deploy", tgt + "/")
check("경로 표기가 달라도 같은 승인을 본다", rc == 0 and '"approved": true' in out.replace("'", '"'), f"rc={rc} {out[:200]}")

# 10) 경로 끝 공백은 디렉터리 정체성이다 — 다른 디렉터리 승인으로 통과하면 안 된다(PR #40 리뷰)
root10 = make_tree()
c = sqlite3.connect(os.path.join(root10, "state", "keyring.db"))
c.execute("""CREATE TABLE IF NOT EXISTS approvals(
    request_id TEXT PRIMARY KEY, kind TEXT NOT NULL, target TEXT NOT NULL,
    title TEXT, state TEXT NOT NULL, decision TEXT,
    created_at INTEGER, answered_at INTEGER, executed_at INTEGER, exec_result TEXT)""")
c.execute("insert or replace into approvals(request_id,kind,target,title,state,decision,created_at) "
          "values('SPACE','deploy','/tmp/release','t','answered','승인',0)")
c.commit(); c.close()
json.dump({"questions": {}}, open(os.path.join(root10, "state", "discord_bridge.json"), "w"))
rc, out, _ = run(root10, "approval_gate.py", "check", "deploy", "/tmp/release ")
check("경로 끝 공백이 다른 대상 승인으로 새지 않는다", rc == 2, f"rc={rc} {out[:200]}")

# 11) 정규화 전에 저장된 비정규 표기(`/tmp/deploy/`)도 같은 대상으로 찾는다(PR #40 리뷰)
root11 = make_tree()
c = sqlite3.connect(os.path.join(root11, "state", "keyring.db"))
c.execute("""CREATE TABLE IF NOT EXISTS approvals(
    request_id TEXT PRIMARY KEY, kind TEXT NOT NULL, target TEXT NOT NULL,
    title TEXT, state TEXT NOT NULL, decision TEXT,
    created_at INTEGER, answered_at INTEGER, executed_at INTEGER, exec_result TEXT)""")
c.execute("insert or replace into approvals(request_id,kind,target,title,state,decision,created_at) "
          "values('LEGACY','deploy','/tmp/deploy/','t','answered','승인',0)")
c.commit(); c.close()
json.dump({"questions": {}}, open(os.path.join(root11, "state", "discord_bridge.json"), "w"))
rc, out, _ = run(root11, "approval_gate.py", "check", "deploy", "/tmp/deploy")
check("비정규 표기로 저장된 기존 승인도 찾는다", rc == 0 and '"approved": true' in out.replace("'", '"'), f"rc={rc} {out[:200]}")

# 12) 취소된 승인은 브리지에 옛 답이 남아 있어도 되살아나지 않는다
root12 = make_tree()
c = sqlite3.connect(os.path.join(root12, "state", "keyring.db"))
c.execute("""CREATE TABLE IF NOT EXISTS approvals(
    request_id TEXT PRIMARY KEY, kind TEXT NOT NULL, target TEXT NOT NULL,
    title TEXT, state TEXT NOT NULL, decision TEXT,
    created_at INTEGER, answered_at INTEGER, executed_at INTEGER, exec_result TEXT)""")
c.execute("insert or replace into approvals(request_id,kind,target,title,state,decision,created_at,answered_at) "
          "values('CANCEL','deploy','/tmp/x','t','cancelled',NULL,0,0)")
c.commit()
c.execute("CREATE TABLE IF NOT EXISTS bridge_state(name TEXT PRIMARY KEY, json TEXT, updated_at INTEGER)")
c.execute("insert or replace into bridge_state(name,json) values('bridge',?)",
          (json.dumps({"questions": {"CANCEL": {"decision": "승인", "title": "t"}}}),))
c.commit(); c.close()
rc, out, _ = run(root12, "approval_gate.py", "check", "deploy", "/tmp/x")
check("취소된 승인은 되살아나지 않는다", rc == 2 and '"approved": false' in out.replace("'", '"'), f"rc={rc} {out[:200]}")

# 12-a) merge 대상 표기가 달라도 같은 PR 로 정규화한다(중복 질문 방지)
root12d = make_tree()
c = sqlite3.connect(os.path.join(root12d, "state", "keyring.db"))
c.execute("""CREATE TABLE IF NOT EXISTS approvals(
    request_id TEXT PRIMARY KEY, kind TEXT NOT NULL, target TEXT NOT NULL,
    title TEXT, state TEXT NOT NULL, decision TEXT,
    created_at INTEGER, answered_at INTEGER, executed_at INTEGER, exec_result TEXT)""")
c.execute("insert or replace into approvals(request_id,kind,target,title,state,decision,created_at,answered_at) "
          "values('CANON','merge','PR-77','t','answered','승인',0,0)")
c.commit(); c.close()
rc, out, _ = run(root12d, "approval_gate.py", "check", "merge", "PR-77-reuse")
check("merge 대상 뒤 설명이 붙어도 같은 승인을 본다", rc == 0 and '"approved": true' in out.replace("'", '"'), f"rc={rc} {out[:200]}")

# 12-b) 이미 실행된 승인은 재사용 후보에서 제외한다(PR #50 구멍 재발 방지)
root12e = make_tree()
c = sqlite3.connect(os.path.join(root12e, "state", "keyring.db"))
c.execute("""CREATE TABLE IF NOT EXISTS approvals(
    request_id TEXT PRIMARY KEY, kind TEXT NOT NULL, target TEXT NOT NULL,
    title TEXT, state TEXT NOT NULL, decision TEXT,
    created_at INTEGER, answered_at INTEGER, executed_at INTEGER, exec_result TEXT)""")
c.execute("CREATE TABLE IF NOT EXISTS bridge_state(name TEXT PRIMARY KEY, json TEXT, updated_at INTEGER)")
_now = int(__import__("time").time())
c.execute("insert or replace into approvals(request_id,kind,target,title,state,decision,created_at,answered_at,executed_at,exec_result) "
          "values('approval-merge-PR-88-1','merge','PR-88','t','answered','Merge and deploy',?,?,?,'merged ok')",
          (_now - 60, _now - 60, _now - 30))
c.execute("insert or replace into bridge_state(name,json) values('bridge',?)",
          (json.dumps({"questions": {"approval-merge-PR-88-1": {"decision": "Merge and deploy", "answered": True}}}),))
c.commit(); c.close()
rc, out, _ = run(root12e, "approval_gate.py", "check", "merge", "PR-88")
check("이미 실행된 승인은 재사용되지 않는다", '"approved": true' not in out.replace("'", '"'), f"rc={rc} {out[:200]}")

# 12-c) "Merge and deploy" 답은 배포 승인을 승계하고, "Merge only" 는 승계하지 않는다
root12f = make_tree()
c = sqlite3.connect(os.path.join(root12f, "state", "keyring.db"))
c.execute("""CREATE TABLE IF NOT EXISTS approvals(
    request_id TEXT PRIMARY KEY, kind TEXT NOT NULL, target TEXT NOT NULL,
    title TEXT, state TEXT NOT NULL, decision TEXT,
    created_at INTEGER, answered_at INTEGER, executed_at INTEGER, exec_result TEXT)""")
c.execute("CREATE TABLE IF NOT EXISTS bridge_state(name TEXT PRIMARY KEY, json TEXT, updated_at INTEGER)")
c.commit(); c.close()
_prev_db = os.environ.get("APPROVAL_DB")
os.environ["APPROVAL_DB"] = os.path.join(root12f, "state", "keyring.db")
try:
    _spec = __import__("importlib.util", fromlist=["util"]).spec_from_file_location(
        "ag_inh", os.path.join(os.path.dirname(os.path.abspath(__file__)), "..", "scripts", "approval_gate.py"))
    _ag = __import__("importlib.util", fromlist=["util"]).module_from_spec(_spec)
    _spec.loader.exec_module(_ag)
    check("'Merge and deploy' 는 배포 포함", _ag.decision_grants_deploy("Merge and deploy") is True)
    check("'Merge only' 는 배포 미포함", _ag.decision_grants_deploy("Merge only") is False)
    _r = _ag.inherit_deploy_approval("approval-merge-PR-77-1", "Merge and deploy", "/tmp/dep77")
    check("배포 승인을 승계한다", bool(_r), str(_r))
    _r2 = _ag.inherit_deploy_approval("approval-merge-PR-77-1", "Merge and deploy", "/tmp/dep77")
    check("승계는 중복 생성하지 않는다", _r == _r2, f"{_r} vs {_r2}")
    _r3 = _ag.inherit_deploy_approval("approval-merge-PR-78-1", "Merge only", "/tmp/dep78")
    check("'Merge only' 는 배포를 승계하지 않는다", _r3 is None, str(_r3))
finally:
    if _prev_db is None:
        os.environ.pop("APPROVAL_DB", None)
    else:
        os.environ["APPROVAL_DB"] = _prev_db

# 13-a) 원장에 행이 없어도 브리지에 답이 온 같은 대상 질문이 있으면 그 답을 재사용한다(중복 질문 방지)
root12c = make_tree()
c = sqlite3.connect(os.path.join(root12c, "state", "keyring.db"))
c.execute("""CREATE TABLE IF NOT EXISTS approvals(
    request_id TEXT PRIMARY KEY, kind TEXT NOT NULL, target TEXT NOT NULL,
    title TEXT, state TEXT NOT NULL, decision TEXT,
    created_at INTEGER, answered_at INTEGER, executed_at INTEGER, exec_result TEXT)""")
c.execute("CREATE TABLE IF NOT EXISTS bridge_state(name TEXT PRIMARY KEY, json TEXT, updated_at INTEGER)")
c.execute("insert or replace into bridge_state(name,json) values('bridge',?)",
          (json.dumps({"questions": {"approval-deploy-/tmp/reuse-1700000000": {"decision": "승인", "title": "t"}}}),))
c.commit(); c.close()
rc, out, _ = run(root12c, "approval_gate.py", "check", "deploy", "/tmp/reuse")
check("원장에 없는 기존 질문 답을 재사용한다", rc == 0 and '"approved": true' in out.replace("'", '"'), f"rc={rc} {out[:200]}")
c = sqlite3.connect(os.path.join(root12c, "state", "keyring.db"))
n = c.execute("select count(*) from approvals").fetchone()[0]
c.close()
check("재사용 시 중복 질문을 새로 만들지 않는다", n == 1, f"rows={n}")

# 13) 오래된(질문 생성 후 TTL 초과) 미실행 승인은 만료돼 새 실행을 통과시키지 않는다
root12b = make_tree()
c = sqlite3.connect(os.path.join(root12b, "state", "keyring.db"))
c.execute("""CREATE TABLE IF NOT EXISTS approvals(
    request_id TEXT PRIMARY KEY, kind TEXT NOT NULL, target TEXT NOT NULL,
    title TEXT, state TEXT NOT NULL, decision TEXT,
    created_at INTEGER, answered_at INTEGER, executed_at INTEGER, exec_result TEXT)""")
old_ts = int(__import__("time").time()) - (48 * 3600)
c.execute("insert or replace into approvals(request_id,kind,target,title,state,decision,created_at,answered_at) "
          "values('STALE','deploy','/tmp/stale','t','answered','승인',?,?)", (old_ts, old_ts))
c.commit(); c.close()
rc, out, _ = run(root12b, "approval_gate.py", "check", "deploy", "/tmp/stale")
check("TTL 지난 미실행 승인은 통과시키지 않는다", rc == 2 and '"approved": false' in out.replace("'", '"'), f"rc={rc} {out[:200]}")

# 13) mark_executed 는 표기가 달라도 실행 기록을 남긴다
root13 = make_tree()
c = sqlite3.connect(os.path.join(root13, "state", "keyring.db"))
c.execute("""CREATE TABLE IF NOT EXISTS approvals(
    request_id TEXT PRIMARY KEY, kind TEXT NOT NULL, target TEXT NOT NULL,
    title TEXT, state TEXT NOT NULL, decision TEXT,
    created_at INTEGER, answered_at INTEGER, executed_at INTEGER, exec_result TEXT)""")
c.execute("insert or replace into approvals(request_id,kind,target,title,state,decision,created_at,answered_at) "
          "values('LEDGER','deploy','/tmp/ledger/','t','answered','승인',0,0)")
c.commit(); c.close()
rc, out, _ = run(root13, "approval_gate.py", "done", "deploy", "/tmp/ledger", "--result", "deploy ok")
c = sqlite3.connect(os.path.join(root13, "state", "keyring.db"))
ex = c.execute("select executed_at from approvals where request_id='LEDGER'").fetchone()[0]
c.close()
check("mark_executed 가 끝 슬래시 표기 차이를 넘어 기록한다", ex is not None, f"executed_at={ex} out={out[:150]}")

for r in (root, root2, root3, root4, root5, root7, root8, root9, root10, root11, root12, root13):
    shutil.rmtree(r, ignore_errors=True)

print()
print(f"{'ALL OK' if not fails else 'FAILURES: ' + ', '.join(fails)}")
sys.exit(0 if not fails else 1)
