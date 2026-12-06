#!/usr/bin/env python3
"""크론(예약 작업)이 버스에 작업을 올리는 글루.

지금까지 예약 작업은 콘솔을 직접 깨웠다. 그래서 배분·결과 회수·스레드 답장·채팅
정리 같은 버스의 이점을 못 받았다. 이 스크립트는 예약 작업이 **직접**
`orchestration.tasks` 에 task 를 넣기만 하면, 나머지(레인 판정→배분→결과 회수)는
기존 파이프라인이 그대로 처리하게 해 준다.

task_id 규칙: `cron-<job-id>-<YYYYMMDDHHMM>` (KST). 같은 예약 작업이 같은 분에 두 번
발행해도 task_id 가 같아 디스패처/기록 단계에서 멱등하게 다뤄진다.

⚠️ 교착 주의 — 이 글루에 의존하면 안 되는 크론이 있다.
  인프라 복구 크론(예: orchestrator-autorecover)은 **절대** 이 글루로 바꾸지 않는다.
  버스(레드판다)가 죽으면 이 스크립트가 넣은 task 도 처리할 주체가 없다. 인프라
  크론은 지금처럼 직접 `start-all.sh` 를 돌려야 한다(그게 그 크론의 존재 이유).
  이 글루는 버스가 살아 있을 때 의미가 있는 **일반 점검/정리 작업**에만 쓴다.
  자세한 내용은 docs/OPERATIONS.md 「크론에서 버스 task 발행하기」.

사용법:
  cron_task.py --job-id repo-pr-triage --title "레포 열린 PR 정리" --lane ops \\
      [--body "본문(없으면 title)"] [--goal "..."] [--context '<json>'] \\
      [--decision-point '<json>']... [--dry-run] [--topic orchestration.tasks]

  --dry-run    : 발행하지 않고 완성된 payload(JSON)만 stdout 으로 낸다.
  --topic      : 발행 토픽 override(기본 orchestration.tasks). 테스트에서 임시 토픽용.
  --now        : task_id 시각 override(ISO8601 또는 YYYYMMDDHHMM). 테스트용.

종료코드: 0 성공, 2 인자 오류, 1 발행 실패.
"""
from __future__ import annotations

import argparse
import json
import os
from pathlib import Path
import subprocess
import sys
from datetime import datetime, timezone, timedelta

BROKERS = os.environ.get("RPK_BROKERS", "127.0.0.1:9092")
DEFAULT_TOPIC = "orchestration.tasks"
KST = timezone(timedelta(hours=9))

# 레인: triage 가 판정하지 않고 크론이 직접 지정할 때 쓰는 값들.
VALID_LANES = {"research", "build", "ops", "decision", "external"}


def _bus_root() -> str:
    env = os.environ.get("KEYRING_BUS_ROOT")
    if env:
        return os.path.abspath(os.path.expanduser(env))
    return str(Path(__file__).resolve().parent.parent)


ROOT = _bus_root()


def _stamp(now: str | None) -> str:
    """task_id 에 붙는 YYYYMMDDHHMM(KST). now override 는 테스트용."""
    if now:
        s = now.strip()
        # ISO8601 이면 파싱해서 KST 로 맞춘다.
        if "-" in s or "T" in s:
            try:
                dt = datetime.fromisoformat(s.replace("Z", "+00:00"))
                if dt.tzinfo is None:
                    dt = dt.replace(tzinfo=KST)
                return dt.astimezone(KST).strftime("%Y%m%d%H%M")
            except Exception:
                pass
        # 이미 YYYYMMDDHHMM 형식이면 그대로.
        if len(s) == 12 and s.isdigit():
            return s
        raise SystemExit(f"--now 형식 오류: {now!r}")
    return datetime.now(KST).strftime("%Y%m%d%H%M")


def build_payload(job_id: str, title: str, lane: str, body: str | None = None,
                  goal: str | None = None, context: dict | None = None,
                  decision_points: list | None = None,
                  now: str | None = None) -> dict:
    """orchestration.tasks 에 넣을 payload 를 만든다(발행은 하지 않는다).

    discord_bridge._ingest 가 만드는 payload 와 같은 모양을 따른다
    (task_id/title/goal/source/decision_points + 선택적 context). 여기에 크론임을
    나타내는 source/job_id/lane 을 더한다. dispatcher 는 context.goal 을 배분
    이벤트에 실어 보내므로 goal 을 context 에도 넣는다.
    """
    if not job_id or not title:
        raise ValueError("job_id 와 title 은 필수입니다.")
    lane = (lane or "ops").strip()
    if lane not in VALID_LANES:
        raise ValueError(f"lane 은 {sorted(VALID_LANES)} 중 하나여야 합니다: {lane!r}")

    stamp = _stamp(now)
    task_id = f"cron-{job_id}-{stamp}"
    body = (body or title).strip()
    goal_text = (goal or body).strip()

    ctx = dict(context or {})
    ctx.setdefault("goal", goal_text)
    ctx.setdefault("source", "cron")
    ctx.setdefault("job_id", job_id)

    payload = {
        "task_id": task_id,
        "title": title.strip(),
        "goal": goal_text,
        "lane": lane,
        "source": "cron",
        "job_id": job_id,
        "decision_points": list(decision_points or []),
        "context": ctx,
        "created_at": datetime.now(KST).isoformat(),
    }
    return payload


def produce(topic: str, payload: dict) -> int:
    """payload 를 토픽에 task_id 키로 produce. 반환: rpk 종료코드."""
    key = payload.get("task_id") or ""
    cmd = ["rpk", "topic", "produce", topic, "-f", "%v"]
    if key:
        cmd[4:4] = ["-k", key]
    p = subprocess.run(cmd,
                       input=json.dumps(payload, ensure_ascii=False).encode(),
                       env=dict(os.environ, RPK_BROKERS=BROKERS),
                       stdout=subprocess.DEVNULL, stderr=subprocess.PIPE)
    if p.returncode != 0:
        sys.stderr.write(p.stderr.decode("utf-8", "replace"))
    return p.returncode


def main(argv: list[str] | None = None) -> int:
    ap = argparse.ArgumentParser(description="예약 작업을 orchestration.tasks 에 발행한다.")
    ap.add_argument("--job-id", required=True, help="크론 작업 식별자(예: repo-pr-triage)")
    ap.add_argument("--title", required=True, help="작업 제목")
    ap.add_argument("--body", default=None, help="작업 본문(없으면 title)")
    ap.add_argument("--goal", default=None, help="배분 이벤트에 실을 goal(없으면 body)")
    ap.add_argument("--lane", default="ops", help="research|build|ops|decision|external")
    ap.add_argument("--context", default=None, help="추가 context JSON 문자열")
    ap.add_argument("--decision-point", action="append", default=[],
                    help="결정 지점 JSON(여러 번 줄 수 있음)")
    ap.add_argument("--topic", default=DEFAULT_TOPIC, help="발행 토픽 override(테스트용)")
    ap.add_argument("--now", default=None, help="task_id 시각 override(테스트용)")
    ap.add_argument("--dry-run", action="store_true", help="발행하지 않고 payload 만 출력")
    args = ap.parse_args(argv)

    try:
        context = json.loads(args.context) if args.context else {}
        if not isinstance(context, dict):
            raise ValueError("--context 는 JSON 객체여야 합니다.")
        dps = []
        for raw in args.decision_point:
            obj = json.loads(raw)
            if not isinstance(obj, dict):
                raise ValueError("--decision-point 는 JSON 객체여야 합니다.")
            dps.append(obj)
        payload = build_payload(
            job_id=args.job_id, title=args.title, lane=args.lane,
            body=args.body, goal=args.goal, context=context,
            decision_points=dps, now=args.now,
        )
    except (ValueError, json.JSONDecodeError) as e:
        print(f"cron_task: {e}", file=sys.stderr)
        return 2

    if args.dry_run:
        print(json.dumps(payload, ensure_ascii=False, indent=2))
        return 0

    rc = produce(args.topic, payload)
    if rc != 0:
        print(f"cron_task: produce 실패 rc={rc} topic={args.topic}", file=sys.stderr)
        return 1
    print(f"cron_task: {payload['task_id']} -> {args.topic}")
    return 0


if __name__ == "__main__":
    sys.exit(main())
