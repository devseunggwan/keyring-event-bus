# 예시: 크론 → 버스 task (레포 열린 PR 정리)

이 문서는 `scripts/cron_task.py` 글루를 쓰는 **예시 예약 작업 정의**다. 인프라 복구
크론(`orchestrator-autorecover`)은 이 방식으로 바꾸지 않는다(교착 — `docs/OPERATIONS.md`
「교착 주의」). 이 예시는 버스가 살아 있을 때만 의미 있는 일반 점검 작업이다.

## 크론 정의 예 (매일 07:00 KST)

```
---
id: repo-pr-triage
title: 레포 열린 PR 정리
mode: task
schedule:
  kind: daily
  timezone: Asia/Seoul
  at: "07:00"
---
아래 한 줄을 실행해 오늘의 PR 점검 task 를 버스에 올린다.

  ~/workspace/orchestrator/scripts/cron_task.py \
    --job-id repo-pr-triage \
    --title "레포 열린 PR 정리 ($(date +%Y-%m-%d))" \
    --lane ops \
    --body "devseunggwan/keyring-event-bus 의 열린 PR·CI 상태·배포 헬스·미처리 결과를 점검하고 정리할 것을 보고한다."

발행되면 나머지(배분→작업 채팅→결과 회수→스레드 답장)는 평소 파이프라인이 처리한다.
발행 실패(버스 죽음 등)면 이 크론은 그 사실만 한 줄로 보고한다(교착 방지: 이 크론은
인프라 복구를 맡지 않는다).
```

## 왜 인프라 크론과 분리하나

- 버스(레드판다)가 죽으면 이 글루가 넣은 task 도 처리 주체가 없다. 그래서 **인프라
  복구는 버스와 무관하게** 직접 `start-all.sh` 로 돈다.
- 이 예시는 버스가 살아 있을 때 PR 점검 같은 **부가 작업**을 파이프라인에 실어 보내는
  용도다. 버스가 죽어 있으면 그냥 발행 실패로 끝나고, 복구는 인프라 크론이 맡는다.
