# approval-gate (praxis 패턴 이식)

praxis `hooks/preflight-gate/merge-gate` 를 이 하네스에 맞게 옮긴 것.

## Spec defines, hook enforces
규칙은 문서에 있다: `SESSION_START.md`, `state/console_handoff.md` 최상단,
`custom-skills/orchestrator_closeout_verification/SKILL.md` 의 Approval routing.
훅은 그 규칙이 실제로 지켜지는지만 본다.

## 두 겹
1. **차단** — `scripts/merge_pr.sh`, `scripts/deploy.sh` 가 `approval_gate.py check` 를 먼저 부른다.
   승인이 없으면 exit 2 로 멈추고, 그 자리에서 `q-keyring` 스레드에 결정 질문을 올린다.
2. **깨우기** — `approval_watch` 훅(60초)이 `approvals` 의 open 을 보고, 디스코드 답이
   착지하면 wake 한다. 답이 없으면 조용히 대기한다.

## Fail-open
`approval_gate.py` 가 인프라 오류로 판정하지 못하면 통과시킨다. 판단 불가는 차단 사유가 아니다.

## No agent-attachable bypass
`KEYRING_APPROVAL_SKIP` 같은 스위치를 두지 않는다. 에이전트가 스스로 우회구를 만들 수 있으면
게이트가 아니다. `--check`(프리플라이트)와 `--rollback`(장애 복구)만 게이트 범위 밖이다.

## Sunset
`review_by: 2027-03-12`. 그때까지 실제 차단이 몇 번 일어났는지 보고, 필요 없으면 걷어낸다.
