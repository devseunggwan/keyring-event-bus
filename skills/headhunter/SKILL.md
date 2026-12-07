---
name: headhunter
description: >
  Use the `headhunter` persona to turn a DE/FDE screening shortlist into a
  per-job recommendation (new vs. existing) that reaches the user's Discord
  thread. Wires the persona id into the dispatch brief, runs recommend_jobs.py,
  and delivers the markdown through the results topic (bridge replies to the
  originating thread) with a REST fallback.
when_to_use: >
  Triggers on "헤드헌터", "공고 추천", "신규/기존 공고", "스레드 기준 추천".
  Do NOT use for the raw screening/PDF build — that is the de-fde-job-screening skill.
verified-against-runtime: false
runtime-verified-note: "persona render + recommend_jobs.py verified 2026-12-07; results→thread reply path depends on the bridge, REST fallback documented."
---

# Headhunter (per-job recommendation)

## Overview

The weekly screener produces a shortlist JSON and a PDF. This skill turns that
shortlist into **one block per job** — the way a headhunter walks a candidate
through openings: new postings first, then the ones still open from earlier
weeks, each with why it fits and what gives pause, then a ranked top 3.

**Core principle:** a job is recommended on the candidate's stated criteria
(경력 4~6년 · 국내+해외 원격 · 시리즈 B~C · 연봉 6,000만+ · 제품/도메인), and
what is not in the data is never invented.

## When to Use

- The user asks for per-job recommendations from the DE/FDE shortlist.
- A `q-keyring` thread requests "기존공고부터 신규공고까지 추천".
- The weekly screening finished and the console wants the recommendation text.

## Persona wiring

`headhunter` lives in `conf/personas.json` (closed vocabulary). Two ways to put
it on a brief:

1. **Dispatch event** — set `context.persona = "headhunter"` on the task record
   before dispatch. `scripts/brief.py` renders the `## 이 대화의 역할` block
   automatically.
2. **Direct render** (checking / hand-run):

   ```bash
   python3 scripts/brief.py --render \
     '{"task_id":"x","title":"t","lane":"research","context":{"persona":"headhunter"}}'
   ```

   The output must contain `## 이 대화의 역할` and `**헤드헌터**`. If it does not,
   the id is misspelled or the library was not deployed.

`lane_defaults` stays `enabled:false` — the persona is opt-in per task, never
attached to a lane automatically.

## Process

### Step 1: Produce the recommendation markdown

```bash
python3 ~/workspace/goals/de-fde-job-trends/hidden_files/recommend_jobs.py \
  ~/workspace/goals/de-fde-job-trends/hidden_files/shortlist_<YYYY-MM-DD>.json
```

It reads `job_history.json`, `company_ratings.json`, `company_stages.json`
from the same folder, and prints markdown (stdout) split into:
head counts → **신규 공고** (first seen this date) → **기존 공고** (seen earlier,
with `N주째`) → **장기게시(불량 의심)** (4주+, not recommended) → **추천 Top 3**.

Keep it under ~4000 chars. If it overflows, `recommend_jobs.py` prints a split
notice on stderr; split at the section boundaries and send in order.

### Step 2: Deliver to the Discord thread

**Path check (verified 2026-12-07).** The bridge (`scripts/discord_bridge.py`
`_reply_result_sync`) follows `orchestration.results` and posts each result to
the originating thread — logs show `replied result <id> -> 200 (thread <id>)`.
So publishing to the results topic **does** reach the thread.

**Size limit — this is the catch.** The bridge truncates a result to
`summary[:1700]` / `content[:1900]` and appends a "확인" button. A full
per-job recommendation is ~7,700 chars, so a single results-topic publish will
be **cut off**. Choose by length:

- **Short recommendation (< ~1,700 chars)** — publish via results topic; the
  bridge replies to the thread:

  ```bash
  scripts/router.sh publish-result \
    '{"task_id":"<id>","status":"done","summary":"<markdown>","chat_id":"<chat id>"}'
  ```

  Confirm: `scripts/consume_all.sh orchestration.results | grep <id>`, then check
  `state/discord_bridge.json` `replied_results` or the bridge log.

- **Long recommendation (the normal case, > ~1,700 chars)** — the results path
  truncates, so post **directly to the thread via REST**, split at section
  boundaries (Discord caps each message at 2000 chars). Use the bot token +
  proxy env, ASCII filename only:

```bash
set -a; source ~/.config/keyring/discord_bot.env; \
        source ~/.config/keyring/orchestrator_proxy.env; set +a
curl -s -X POST \
  "https://discord.com/api/v10/channels/<thread_id>/messages" \
  -H "Authorization: Bot $DISCORD_BOT_TOKEN" \
  -H "Content-Type: application/json" \
  -d "$(python3 -c 'import json,sys;print(json.dumps({"content":open(sys.argv[1]).read()}))' /tmp/rec.md)"
```

(Discord caps message content at 2000 chars — split long markdown into several
POSTs at section boundaries. For a file, use multipart and an ASCII filename.)

## Done when

- The recommendation markdown was produced from the real shortlist.
- It is visible on the originating Discord thread (results reply or REST POST).
- New vs. existing split matches `job_history.json` `first_seen` values.
