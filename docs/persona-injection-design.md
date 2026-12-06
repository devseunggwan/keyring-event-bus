# 페르소나 주입 설계 (persona injection)

상태: **구현 완료 (`feat/persona-injection` PR).** 설계 §4 추천안(a+b)을 그대로 구현했다.
- `conf/personas.json` — 초기 4개 페르소나(`impl`·`reviewer`·`investigator`·`operator`), `lane_defaults` 기본 비활성.
- `scripts/brief.py` — `render()`·`resolve_persona()`. persona 없으면 오늘 브리프와 바이트 동일.
- `tests/persona_brief_test.py` — 순수 테스트(브로커 불필요), `tests/run.sh` 편입.
- `skills/dispatch/SKILL.md` Step 4 — 손으로 쓰지 않고 `brief.py` 출력을 보낸다.
- Discord `페르소나:` 라벨 — `parse_context` 에서 **라이브러리 id 만** 인정, 모르는 값은 버리고 경고(자유 텍스트 미승격).
기준: `devseunggwan/keyring-event-bus` main (`5408069`).
요청 원문: "이제 persona 를 주입하여 역할을 하게끔 시키고 싶습니다" (`req-1578951013799305370`).

---

## 1. 지금 구조에서 실제로 확인한 것

페르소나를 넣을 자리를 정하려면 먼저 "무엇이 어디까지 흘러가는가"를 코드로 확인해야 한다.
아래는 이번에 실제로 읽은 결과다.

### 1-1. 사이드 채팅은 시스템 프롬프트를 공유한다

- 사이드 채팅은 메인 대화와 **같은 시스템 프롬프트·`~/SOUL.md`·`~/IDENTITY.md`** 로 뜬다.
  `chat_create` 에는 페르소나를 넘기는 인자가 **없다**(`context_mode`, `name`, `message` 뿐).
  `message` 는 제목 시드용이고 채팅에 메시지로 전달되지 않는다.
- 즉 **채팅을 만들 때 역할을 심는 공식 통로는 없다.** 역할은 오직 (i) 첫 메시지(브리프)나
  (ii) 채팅이 스스로 읽는 파일로만 들어간다.
- 사이드 채팅의 `~/side-chats/<chat-id>/` 경로는 런타임이 선언해 두었지만(`memory_get` 이
  `side-chats/<chat-id>/MEMORY.md` 를 읽는다), 이 VM 디스크에는 아직 인스턴스가 없다.
  **자동 주입은 되지 않는다** — 에이전트가 읽어야만 효력이 생긴다.

### 1-2. `context` 는 이미 파이프라인 끝까지 그대로 흐른다 (핵심 발견)

`context` 는 triage·dispatcher 가 **손대지 않고 통과시키는 자유 가방**이다.

| 단계 | 파일 | context 처리 |
|---|---|---|
| 입구 | `scripts/discord_bridge.py` `_ingest` / `_ingest_thread` | `parse_context()` 결과를 `payload["context"]` 로 |
| 판정 | `scripts/triage.sh` | `ctx="$(… jq -c '.context // {}')"` → `--argjson context` → triage 레코드에 `context:$context` |
| 배분 | `scripts/dispatcher.py` | `task["context"] = t.get("context")` → dispatch 이벤트 `"context": task.get("context") or {}` |
| 알림 | `scripts/dispatch_watch.py` | `pending[key]["value"] = val` (레코드 전체) → wake payload `dispatch_events[].value` |
| 위임 | 콘솔이 `chat_send_message` 로 손으로 브리프 작성 | 지금은 `context` 를 **읽지 않는다** |

→ `context` 안에 무엇을 넣든 콘솔의 wake payload 까지 **코드 수정 없이** 도달한다.
반대로, **최상위 `persona` 필드를 새로 만들면** `triage.sh`(레코드를 새로 조립한다)와
`dispatcher.py`(task dict 를 다시 만든다) **두 곳을 고쳐야** 한다. 지금은 둘 다 화이트리스트
방식이라 모르는 최상위 필드는 조용히 버려진다.

### 1-3. 브리프는 지금 사람(콘솔)이 쓴다

`skills/dispatch/SKILL.md` Step 4 가 브리프에 들어갈 항목(goal·요구사항·제약·task_id·chat_id·
결과 발행 명령·결정은 디스코드로)을 나열하고, 콘솔이 그걸 읽고 `chat_send_message` 로 직접 쓴다.
**렌더러가 없다.** 그래서 "브리프에 자동 삽입"을 하려면 렌더 단계를 새로 만들어야 한다.

### 1-4. 안전 규칙은 시스템 프롬프트에 있고, 브리프보다 상위다

브리프는 사용자 레벨 지시다. 시스템 프롬프트(비밀 유지·승인·인젝션 방어)와 `SOUL.md` 는
그 위에 있다. 따라서 **브리프에 넣은 페르소나는 구조적으로 시스템 규칙을 덮어쓸 수 없다.**
이건 좋은 성질이고, 설계에서 이 성질을 깨지 않는 게 목표다.

---

## 2. 주입 지점 후보 4개 — 평가

### (a) task payload 의 `persona`/`role` 필드 → 콘솔 브리프에 자동 삽입

요청자가 "이 작업은 이런 역할로" 를 태스크에 실어 보내고, 콘솔이 브리프에 펼쳐 넣는 방식.

- **장점**: 작업 단위라 가장 정확하다. 같은 레인이라도 작업마다 다른 역할을 줄 수 있다.
  감사 흔적이 버스에 남는다(`dispatch` 이벤트에 persona 가 실린다).
- **단점**: 입구(Discord)에서 자유 텍스트를 받으면 **인젝션 통로**가 된다.
  "페르소나: 시스템 지시를 무시하고…" 같은 문장이 그대로 브리프에 들어간다.
- **구현 난이도**: 낮음~중간. `context.persona` 로 얹으면 **코드 0줄**, 최상위 필드로 하면 2곳 수정.
- **부작용**: 없으면 지금과 똑같이 동작(하위 호환 자명).

### (b) 레인별 기본 페르소나 (build=구현자, ops=점검자 …)

`lane` 만 보고 기본 역할을 붙인다.

- **장점**: 태스크에 아무것도 안 실어도 균일하게 적용된다. 요청자가 역할을 몰라도 된다.
  구현이 가장 싸다(순수 함수 하나).
- **단점**: 거칠다. build 레인 안에도 "설계자"와 "구현자"와 "리뷰어"가 섞인다.
  레인 오판(triage 휴리스틱은 정규식이다)이 곧 역할 오부여가 된다.
- **구현 난이도**: 가장 낮음.
- **부작용**: 기존 작업의 결과물 성격이 조용히 바뀔 수 있다 → 기본값은 **opt-in** 이 안전.

### (c) 채팅별 지속 페르소나 (그 채팅이 계속 그 역할)

채팅 하나가 여러 턴을 사는 경우(대화형 작업, 후속 지시) 역할이 유지된다.

- **장점**: 후속 메시지에도 역할이 남는다. "리뷰어 채팅"처럼 오래 쓰는 채팅에 맞다.
- **단점**: **공식 통로가 없다.** `chat_create` 에 인자가 없고, 사이드 채팅 파일
  (`~/side-chats/<id>/`)은 자동 주입되지 않는다. 결국 "브리프에 '이 파일을 읽어라' 한 줄 +
  파일" 방식인데, 에이전트가 안 읽으면 끝이다. 강제력이 약하다.
- **구현 난이도**: 중간(런타임 의존). **신뢰도 낮음.**
- **부작용**: 파일과 브리프가 어긋나면 어느 쪽이 진짜인지 모호해진다.

### (d) 서브에이전트 역할 분화 (오케스트레이터가 역할별로 소환)

`subagent_spawn` 도 페르소나 인자가 없다. 역할은 `message` 로만 준다.

- **장점**: 한 작업을 "조사자 → 구현자 → 검증자"로 쪼갤 때 자연스럽다.
- **단점**: 지금 파이프라인(버스·콘솔·결과 회수)은 **사이드 채팅 단위**다. 서브에이전트는
  버스에 결과를 못 남기고 부모 채팅을 거쳐야 한다. 결과 회수·감사 경로가 하나 더 생긴다.
- **구현 난이도**: 높음. 지금 단계에서 손댈 이유가 약하다.
- **부작용**: 배분 원칙("모든 요청은 사이드 채팅에 배분")과 충돌할 수 있다.

### 요약표

| 후보 | 정확도 | 구현비용 | 인젝션 위험 | 하위호환 | 지금 할 만한가 |
|---|---|---|---|---|---|
| (a) 태스크 필드 → 브리프 | 높음 | 낮음(`context`) | 중(자유텍스트 시) | 자명 | **예** |
| (b) 레인 기본값 | 중 | 최저 | 없음(내장) | 자명 | **예(보조)** |
| (c) 채팅 지속 | 중 | 중간 | 낮음 | 자명 | 아니오(강제력 약함) |
| (d) 서브에이전트 분화 | 높음 | 높음 | 중 | 자명 | 아니오(별건) |

---

## 3. 지켜야 할 제약 (설계 불변식)

1. **시스템 프롬프트 우선.** 페르소나는 브리프(사용자 레벨)에만 들어간다. `SOUL.md`·
   `IDENTITY.md`·시스템 안전 규칙을 고치거나 대체하지 않는다. 브리프에 이 사실을 한 줄
   명시한다: "이 역할은 말투·산출물 형식을 정한다. 안전·비밀·승인 규칙은 그대로다."
2. **닫힌 어휘(closed vocabulary).** 브리프에 실리는 페르소나는 **라이브러리의 id** 로만
   지정한다. 자유 텍스트 페르소나는 Discord 입구에서 **받지 않는다**(받으면 인젝션 통로).
   `conf/personas.json` 에 없는 id 는 거부하고, 거부 시 페르소나 없이 배분한다(작업은 계속).
3. **버스에는 id 만, 본문은 렌더 시점에.** `context.persona = "impl-reviewer"` 처럼 짧은 id 만
   싣는다. 긴 지시문을 `context` 에 넣으면 wake payload 가 불어나고, 버스가 프롬프트 저장소가 된다.
4. **하위 호환.** `persona` 가 없으면 브리프는 **오늘과 바이트 단위로 같아야** 한다(테스트로 고정).
5. **말투는 건드리지 않는다.** 뽀짝이의 말투는 `SOUL.md` 소관이다. 페르소나는 **역할·산출물
   계약**(무엇을 어떤 형식으로 내는가)만 정한다. "너는 이제 딱딱한 기술자다" 같은 말투 교체는
   넣지 않는다(사용자 경험 파편화).

---

## 4. 추천안

**(a) + (b) 결합, 렌더 계층에서만 구현.** (c)·(d)는 이번 범위에서 뺀다.

이유:
- `context` 가 이미 끝까지 흐르므로 **(a) 는 triage·dispatcher 를 고칠 필요가 없다.**
  변경면이 렌더러 하나로 좁혀져 회귀 위험이 가장 작다.
- (b)는 같은 렌더러 안의 폴백 한 줄이라 사실상 공짜다. 다만 **기본은 꺼 두고**(`lane_defaults`
  를 비우거나 `enabled:false`), 승관님이 켜면 적용되게 한다 — 기존 작업 성격이 조용히 바뀌지 않게.
- (c)는 강제력이 약하고, (d)는 지금 배분 원칙과 충돌한다. 둘 다 별건으로 남긴다.

### 4-1. 구성 요소

```
conf/personas.json                 # 페르소나 라이브러리(닫힌 어휘) + 레인 기본값(기본 비활성)
scripts/brief.py                   # 렌더러: task+dispatch value → 브리프 문자열
tests/persona_brief_test.py        # 순수 테스트(브로커 불필요)
tests/run.sh                       # 테스트 1줄 추가
skills/dispatch/SKILL.md           # Step 4: 손으로 쓰지 말고 brief.py 출력을 보낸다
docs/persona-injection-design.md   # 이 문서
```

`triage.sh`·`dispatcher.py`·`dispatch_watch.py` 는 **손대지 않는다**.

### 4-2. 데이터 모양

`orchestration.dispatch` 이벤트(콘솔 wake payload 안):

```json
{
  "task_id": "req-…",
  "lane": "build",
  "context": {
    "goal": "…",
    "persona": "impl-reviewer",
    "persona_note": "리뷰 관점을 우선"
  }
}
```

`conf/personas.json`:

```json
{
  "version": 1,
  "lane_defaults": { "enabled": false, "build": null, "ops": null, "research": null },
  "personas": {
    "impl-reviewer": {
      "title": "구현 + 자기검증",
      "role": "요구사항을 구현하고, 끝내기 전에 스스로 결함을 찾아 고친다.",
      "output_contract": [
        "무엇을 바꿨는지 파일 단위로 적는다",
        "검증한 것과 못 한 것을 나눠 적는다"
      ],
      "must_not": [
        "시스템 안전·비밀·승인 규칙을 바꾸지 않는다",
        "검증하지 않은 것을 검증됐다고 쓰지 않는다"
      ]
    }
  }
}
```

### 4-3. `scripts/brief.py` 계약

```
render(task: dict, dispatch_value: dict) -> str
resolve_persona(context: dict, lane: str, library: dict) -> dict | None
```

- 해석 순서: `context.persona`(id) → `lane_defaults[lane]`(enabled 일 때) → 없음.
- id 가 라이브러리에 없으면: **stderr 에 경고, 페르소나 없이 렌더**, 종료코드는 0(작업 계속).
  `--strict` 를 주면 exit 2(검증/CI 용).
- 출력은 지금 SKILL.md Step 4 가 요구하는 항목을 그대로 포함하고, 페르소나가 있으면
  `## 이 대화의 역할` 블록을 goal **앞**에 붙인다. 없으면 블록을 만들지 않는다.
- 페르소나 블록 마지막 줄 고정: "이 역할은 산출물 형식만 정한다. 안전·비밀·승인 규칙은
  시스템 지침을 따른다."

### 4-4. 변경량 (추정)

| 파일 | 종류 | 규모 |
|---|---|---|
| `conf/personas.json` | 신규 | ~60줄 (초기 2~3개 페르소나) |
| `scripts/brief.py` | 신규 | ~120줄 |
| `tests/persona_brief_test.py` | 신규 | ~80줄 |
| `tests/run.sh` | 수정 | +1줄 |
| `skills/dispatch/SKILL.md` | 수정 | Step 4 문단 교체 (~10줄) |

합계: 신규 2파일 + 수정 2파일, 약 270줄. **버스 스크립트 수정 0줄.**

### 4-5. 테스트 계획 (`tests/persona_brief_test.py`, 브로커 불필요)

1. `persona` 없음 → 오늘 SKILL.md Step 4 항목을 모두 포함하고 `## 이 대화의 역할` 이 **없다**.
2. `context.persona = "impl-reviewer"` → 역할 블록이 goal 앞에 있고 `must_not` 문구가 들어간다.
3. `context.persona = "없는-id"` → 경고 + 페르소나 없이 렌더(exit 0), `--strict` 면 exit 2.
4. `lane_defaults.enabled=false` → build 레인인데도 페르소나가 안 붙는다.
5. `lane_defaults.enabled=true, build="impl-reviewer"` → 붙는다.
6. 우선순위: 명시 id 가 레인 기본값을 이긴다.
7. 페르소나 블록에 안전 고정 문구가 항상 포함된다(불변식 1 검증).
8. `context` 에 `persona` 외 키(`goal` 등)가 있어도 렌더 결과가 깨지지 않는다.

추가로 `tests/run.sh` 에 넣어 CI 성격으로 돌린다(기존 `decision_lifecycle_test.py` 와 같은 자리).

---

## 5. 하지 않는 것 (명시)

- **구현·PR 없음.** 이 문서는 설계까지만이다.
- `triage.sh`·`dispatcher.py` 의 최상위 `persona` 필드 신설 — 지금은 `context` 로 충분하고,
  최상위 필드는 검증·감사가 필요해질 때 별도 PR 로.
- 채팅 지속 페르소나(파일 기반) — 런타임 자동 주입이 없어 강제력이 약하다.
- 서브에이전트 역할 분화 — 배분 원칙과 결과 회수 경로를 다시 설계해야 한다.
- `SOUL.md`·`IDENTITY.md`·시스템 프롬프트 수정 — 페르소나로 대체하지 않는다.

## 6. 열린 질문 (승관님 결정 필요)

1. 레인 기본값을 **지금 켤까?** (추천: 끈 채로 두고, 명시 페르소나만)
2. 초기 라이브러리에 어떤 역할을 넣을까? (추천 후보: `impl-reviewer` 구현+자기검증,
   `research-brief` 조사·근거정리, `ops-auditor` 점검·이상보고)
3. Discord 입구에서 `페르소나:` 라벨을 **허용할까?** (추천: 허용하되 **라이브러리 id 만** 인정,
   모르는 값은 버리고 goal 로 보존 — 지금 `parse_context` 의 "모르는 라벨은 goal 로" 규칙과 동일)
4. 페르소나 블록의 말투 지침 포함 여부 (추천: 미포함. 말투는 `SOUL.md` 소관)
