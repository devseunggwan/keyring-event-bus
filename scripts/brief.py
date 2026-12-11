#!/usr/bin/env python3
"""브리프 렌더러 (persona injection).

설계: docs/persona-injection-design.md §4.
- 페르소나는 **브리프(사용자 레벨)** 에만 들어간다. 시스템 프롬프트·SOUL·IDENTITY 는 건드리지 않는다.
- 라이브러리(conf/personas.json)에 있는 **id 만** 인정한다(닫힌 어휘). 모르는 id 는 경고 후
  페르소나 없이 렌더하고 계속한다(exit 0). `--strict` 면 exit 2.
- 페르소나가 없으면 출력은 오늘의 브리프와 **바이트 단위로 같다**(하위 호환, 테스트로 고정).

CLI:
    python3 scripts/brief.py --dispatch-event <json>     # dispatch 이벤트 레코드 → 브리프 stdout
    python3 scripts/brief.py --task-id <id>              # dispatch 토픽에서 그 레코드를 찾아 렌더
    python3 scripts/brief.py --render <json> [--strict]  # task/dispatch 값을 직접 넘김(테스트·검증용)
    python3 scripts/brief.py --verify <file> ...         # 보내려는 브리프가 렌더 결과와 일치하는지 검증

순수 함수(import 해서 씀):
    resolve_persona(context, lane, library) -> dict | None
    render(task, dispatch_value) -> str
"""
from __future__ import annotations

import argparse
import json
import os
import sys
from pathlib import Path

ROOT = os.path.abspath(os.environ.get("KEYRING_BUS_ROOT")
                       or str(Path(__file__).resolve().parent.parent))
LIBRARY_PATH = os.path.join(ROOT, "conf", "personas.json")

# 불변식 1: 이 문구는 페르소나 블록에 항상 붙는다. 시스템 규칙을 덮지 않는다는 선언.
# 불변식 1·5: 이 문구는 페르소나 블록에 항상 붙는다. 역할은 산출물 형식만 정하고,
# 말투는 SOUL.md 소관, 시스템 안전 규칙은 그대로라는 선언(설계 §4.3).
PERSONA_SAFETY_LINE = ("이 역할은 산출물 형식만 정한다. 안전·비밀·승인 규칙은 "
                       "시스템 지침을 따른다.")
PERSONA_BLOCK_HEADER = "## 이 대화의 역할"


# --------------------------------------------------------------------- library

def load_library(path: str | None = None) -> dict:
    """personas.json 을 읽는다. 없거나 깨지면 빈 라이브러리(페르소나 없음)로 계속."""
    p = path or LIBRARY_PATH
    try:
        with open(p, encoding="utf-8") as f:
            data = json.load(f)
        if not isinstance(data, dict):
            raise ValueError("library root is not an object")
        data.setdefault("personas", {})
        data.setdefault("lane_defaults", {})
        return data
    except FileNotFoundError:
        return {"version": 0, "personas": {}, "lane_defaults": {}}
    except (json.JSONDecodeError, ValueError) as e:
        print(f"warn: personas.json 를 읽지 못했습니다({e}) — 페르소나 없이 진행", file=sys.stderr)
        return {"version": 0, "personas": {}, "lane_defaults": {}}


def _persona_by_id(pid, library: dict) -> dict | None:
    if not isinstance(pid, str):
        return None
    pid = pid.strip()
    if not pid:
        return None
    personas = library.get("personas") or {}
    persona = personas.get(pid)
    if isinstance(persona, dict):
        out = dict(persona)
        out["id"] = pid
        return out
    return None


def _lane_default_id(lane, library: dict) -> str | None:
    """lane_defaults 가 enabled 일 때만 그 레인의 기본 id 를 돌려준다."""
    defaults = library.get("lane_defaults") or {}
    if not defaults.get("enabled"):
        return None
    lane = (lane or "").strip()
    if not lane:
        return None
    val = defaults.get(lane)
    return val if isinstance(val, str) and val.strip() else None


# ------------------------------------------------------------------- resolver

def resolve_persona(context: dict, lane: str, library: dict) -> dict | None:
    """해석 순서: context.persona(id) → lane_defaults[lane](enabled 일 때) → None.

    라이브러리에 없는 id 는 **버린다**(자유 텍스트를 브리프로 승격하지 않는다).
    호출자(CLI)가 경고를 남기도록, 여기서는 조용히 None 을 돌려준다.
    """
    context = context or {}
    # Discord 입구에서 거부된 persona 는 표식(persona_rejected)으로 남는다.
    # 그러면 레인 기본값으로 폴백하지 않는다(두 입구가 같은 결과를 내도록).
    if context.get("persona_rejected"):
        return None
    explicit = context.get("persona")
    if isinstance(explicit, str) and explicit.strip():
        persona = _persona_by_id(explicit, library)
        if persona is not None:
            return persona
        # 명시 id 가 라이브러리에 없다 — 레인 기본값으로 폴백하지 않고 '없음'으로 확정.
        # (모르는 값을 조용히 다른 역할로 바꾸면 사용자 의도와 어긋난다.)
        return None
    lane_id = _lane_default_id(lane, library)
    if lane_id:
        return _persona_by_id(lane_id, library)
    return None


# --------------------------------------------------------------------- render

def _goal_text(task: dict, dispatch_value: dict) -> str:
    ctx = (task.get("context") or {})
    goal = (ctx.get("goal") or dispatch_value.get("goal")
            or task.get("goal") or task.get("title") or "")
    return str(goal).strip()


def _bullet_list(items) -> str:
    out = []
    for it in items or []:
        it = str(it).strip()
        if it:
            out.append(f"- {it}")
    return "\n".join(out)


def render_persona_block(persona: dict) -> str:
    """페르소나 → '## 이 대화의 역할' 블록. 항상 안전 고정 문구로 끝난다."""
    title = persona.get("title") or persona.get("id") or ""
    role = persona.get("role") or ""
    lines = [PERSONA_BLOCK_HEADER]
    head = f"**{title}**"
    if persona.get("id"):
        head += f" (`{persona['id']}`)"
    lines.append(head)
    if role:
        lines.append(role)
    contract = persona.get("output_contract") or []
    if contract:
        lines.append("")
        lines.append("산출물 계약:")
        lines.append(_bullet_list(contract))
    must_not = persona.get("must_not") or []
    if must_not:
        lines.append("")
        lines.append("하지 말 것:")
        lines.append(_bullet_list(must_not))
    lines.append("")
    lines.append(PERSONA_SAFETY_LINE)
    return "\n".join(lines)


def render_base(task: dict, dispatch_value: dict) -> str:
    """페르소나 없는 브리프(= 오늘의 브리프). 이 함수의 출력이 하위 호환 기준이다.

    skills/dispatch/SKILL.md Step 4 가 요구하는 항목을 담는다: goal, task_id, chat_id,
    결과 발행 명령, 결정은 디스코드로.
    """
    task_id = (task.get("task_id") or dispatch_value.get("task_id") or "").strip()
    chat_id = (task.get("chat_id") or "").strip()
    goal = _goal_text(task, dispatch_value)
    lane = (task.get("lane") or dispatch_value.get("lane") or "").strip()

    parts = [f"# 작업 브리프: {task_id}" if task_id else "# 작업 브리프"]
    if lane:
        parts.append(f"- lane: {lane}")
    if task_id:
        parts.append(f"- task_id: {task_id}")
    if chat_id:
        parts.append(f"- chat_id: {chat_id}")
    parts.append("")
    parts.append("## 목표")
    parts.append(goal or "(goal 없음)")
    parts.append("")
    parts.append("## 마칠 때")
    result_cmd = (
        "scripts/router.sh publish-result "
        f"'{{\"task_id\":\"{task_id}\",\"status\":\"done\","
        f"\"summary\":\"<한 줄>\",\"chat_id\":\"{chat_id}\",\"decisions\":[]}}'"
    )
    parts.append("- 결과를 버스에 발행한다:")
    parts.append("")
    parts.append("```bash")
    parts.append(result_cmd)
    parts.append("```")
    parts.append("")
    parts.append("- 사용자가 정해야 할 일은 채팅으로 묻지 않고, 결과의 `decisions[]` 배열에 결정마다 하나씩 넣는다. 브리지가 결정마다 별도 디스코드 스레드를 만든다. `summary` 에 결정을 섞지 않는다.")
    parts.append("  결정 요소 스키마: `{\"title\",\"why\",\"facts\":[],\"options\":[{\"label\",\"impact\"}],\"recommended\",\"recommended_reason\",\"if_no_decision\"}`.")
    parts.append("  **모든 결정 질문에는 `options` 가 필수다.** options 없이 올리면 답이 자유 텍스트로 와 결정으로 소비되지 않는다. 자유 서술이 필요해도 options 를 넣고 마지막에 자유 입력을 허용한다.")
    parts.append("  (레거시: `scripts/router.sh ask '<json>'` — 새 결정은 `decisions[]` 를 쓴다.)")
    return "\n".join(parts)


def render(task: dict, dispatch_value: dict, library: dict | None = None,
           warn: bool = True) -> str:
    """브리프 문자열. persona 있으면 역할 블록을 goal **앞**(브리프 맨 위)에 붙인다."""
    task = task or {}
    dispatch_value = dispatch_value or {}
    library = library if library is not None else load_library()
    lane = (task.get("lane") or dispatch_value.get("lane") or "").strip()
    context = task.get("context") or dispatch_value.get("context") or {}

    persona = resolve_persona(context, lane, library)
    if persona is None and warn:
        explicit = context.get("persona")
        if isinstance(explicit, str) and explicit.strip():
            known = ", ".join(sorted((library.get("personas") or {}).keys())) or "(없음)"
            print(f"warn: 알 수 없는 persona id '{explicit}' — 라이브러리에 없음"
                  f"(허용: {known}). 페르소나 없이 진행합니다.", file=sys.stderr)

    base = render_base(task, dispatch_value)
    if persona is None:
        return base
    return render_persona_block(persona) + "\n\n" + base


# -------------------------------------------------------------------- verify
#
# 손으로 쓴 브리프가 brief.py 렌더 결과를 대신하지 못하게 하는 검증 장치.
# 문구만으로는 안 지켜진 게 실측으로 드러났다(헌드헌터 must_not 이 배분 브리프에
# 한 번도 안 실림). 그래서 콘솔이 보내려는 텍스트를 렌더 결과와 **바이트 대조**하고,
# 어긋나면 페르소나·must_not 블록 누락을 구체적으로 짚어 exit≠0 으로 막는다.

def _norm_trailing(s: str) -> str:
    """끝의 개행만 정규화한다(본문 내부는 건드리지 않는다)."""
    return (s or "").rstrip("\n")


def verify(sent_text: str, task: dict, dispatch_value: dict,
           library: dict | None = None) -> tuple[bool, list[str]]:
    """보내려는 브리프가 렌더 결과와 일치하는지 확인한다.

    반환: (ok, problems). ok=False 면 problems 에 무엇이 빠지고/달라졌는지 담힌다.
    - 1차: 렌더 결과와 바이트 대조(끝 개행만 정규화). 완전히 같으면 통과.
    - 2차: 렌더 결과가 보내는 텍스트에 **통째로** 들어 있으면 통과(스킬이 허용하는
      '렌더 결과 뒤에 과제별 제약을 덧붙임' 케이스). 빠진 조각이 있으면 실패.
    - 실패 시: 페르소나 블록·must_not·안전 문구·결과 명령 중 무엇이 빠졌는지 짚는다.
    """
    task = task or {}
    dispatch_value = dispatch_value or {}
    library = library if library is not None else load_library()
    lane = (task.get("lane") or dispatch_value.get("lane") or "").strip()
    context = task.get("context") or dispatch_value.get("context") or {}
    persona = resolve_persona(context, lane, library)

    expected = render(task, dispatch_value, library, warn=False)
    sent_norm = _norm_trailing(sent_text)
    exp_norm = _norm_trailing(expected)

    # 페르소나가 없어야 하는데 역할 블록이 끼어 있으면 잘못된 주입 — 서브스트링 통과보다 먼저 막는다.
    if persona is None and PERSONA_BLOCK_HEADER in sent_text:
        return False, ["페르소나가 지정되지 않았는데 역할 블록이 들어 있습니다."]

    # 1차: 완전 일치.
    if sent_norm == exp_norm:
        return True, []
    # 2차: 렌더 결과가 보내는 텍스트에 통째로 들어 있으면(뒤에 덧붙임) 통과.
    if exp_norm and exp_norm in sent_norm:
        return True, []

    problems: list[str] = ["보내려는 브리프가 brief.py 렌더 결과를 담고 있지 않습니다(손편집 의심)."]

    if persona is not None:
        title = persona.get("title") or persona.get("id") or ""
        if PERSONA_BLOCK_HEADER not in sent_text:
            problems.append(f"페르소나 역할 블록('{PERSONA_BLOCK_HEADER}')이 빠졌습니다.")
        if title and title not in sent_text:
            problems.append(f"페르소나 제목('{title}')이 빠졌습니다.")
        for item in persona.get("must_not") or []:
            item = str(item).strip()
            if item and f"- {item}" not in sent_text:
                problems.append(f"must_not 항목이 빠졌습니다: {item}")
        if PERSONA_SAFETY_LINE not in sent_text:
            problems.append("페르소나 안전 고정 문구가 빠졌습니다.")

    # 베이스 브리프 최소 요건(결과 명령·목표) — 손편집이 통째로 빠뜨리는 것을 막는다.
    task_id = (task.get("task_id") or dispatch_value.get("task_id") or "").strip()
    if task_id and task_id not in sent_text:
        problems.append(f"task_id('{task_id}')가 브리프에 없습니다.")
    if "publish-result" not in sent_text:
        problems.append("결과 발행 명령(publish-result)이 빠졌습니다.")
    if "## 목표" not in sent_text:
        problems.append("'## 목표' 절이 빠졌습니다.")

    return False, problems


# ------------------------------------------------------------------------ CLI

def _load_dispatch_event(args) -> dict:
    if args.dispatch_event:
        return json.loads(args.dispatch_event)
    if args.render:
        return json.loads(args.render)
    if args.task_id:
        import subprocess  # dispatch 토픽에서 그 task 를 찾아 렌더(편의용)
        script = os.path.join(ROOT, "scripts", "consume_all.sh")
        p = subprocess.run(["bash", script, "orchestration.dispatch"],
                           capture_output=True, timeout=30)
        for line in (p.stdout.decode("utf-8", "replace") or "").splitlines():
            try:
                rec = json.loads(line)
            except json.JSONDecodeError:
                continue
            val = rec.get("value")
            if isinstance(val, str):
                try:
                    val = json.loads(val)
                except json.JSONDecodeError:
                    continue
            if isinstance(val, dict) and val.get("task_id") == args.task_id:
                return val
        raise SystemExit(f"dispatch 이벤트에서 task_id={args.task_id} 를 찾지 못했습니다")
    return {}


def main(argv=None) -> int:
    ap = argparse.ArgumentParser(description="페르소나 인지 브리프 렌더러")
    ap.add_argument("--dispatch-event", help="dispatch 이벤트 JSON 문자열")
    ap.add_argument("--render", help="task/dispatch 값 JSON 문자열(테스트용)")
    ap.add_argument("--task-id", help="dispatch 토픽에서 찾을 task_id")
    ap.add_argument("--chat-id", help="Step 3 에서 만든 새 chat_id(브리프·결과 명령에 들어간다)")
    ap.add_argument("--strict", action="store_true",
                    help="알 수 없는 persona id 면 exit 2 (검증/CI 용)")
    ap.add_argument("--verify",
                    help="이 텍스트파일이 brief.py 렌더 결과와 일치하는지 검증(손편집 차단). "
                         "--dispatch-event/--render/--task-id 로 기대 브리프를 정한다")
    args = ap.parse_args(argv)

    library = load_library()
    event = _load_dispatch_event(args)
    # dispatch 이벤트는 그 자체가 task+dispatch value 를 겸한다.
    task = {"task_id": event.get("task_id"), "lane": event.get("lane"),
            "chat_id": args.chat_id or event.get("chat_id") or "",
            "context": event.get("context") or {}, "goal": event.get("goal")}

    explicit = (task.get("context") or {}).get("persona")
    unknown = (isinstance(explicit, str) and explicit.strip()
               and _persona_by_id(explicit, library) is None)

    if args.verify:
        try:
            with open(args.verify, encoding="utf-8") as f:
                sent_text = f.read()
        except FileNotFoundError:
            print(f"verify: 파일을 찾지 못했습니다: {args.verify}", file=sys.stderr)
            return 3
        ok, problems = verify(sent_text, task, event, library)
        if ok:
            print("verify: OK — 렌더 결과와 일치합니다.")
            return 0
        print("verify: FAIL — 손으로 쓴 브리프가 렌더 결과를 대신하지 못합니다.",
              file=sys.stderr)
        for p in problems:
            print(f"  - {p}", file=sys.stderr)
        print("\n다음으로 다시 렌더하세요:\n"
              "  python3 scripts/brief.py --dispatch-event \"$event\" --chat-id \"$chat_id\"",
              file=sys.stderr)
        return 1

    text = render(task, event, library, warn=True)
    sys.stdout.write(text)
    if not text.endswith("\n"):
        sys.stdout.write("\n")
    if unknown and args.strict:
        print(f"strict: 알 수 없는 persona id '{explicit}'", file=sys.stderr)
        return 2
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
