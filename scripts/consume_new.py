#!/usr/bin/env python3
"""토픽의 새 레코드만 파티션 오프셋 포인터로 읽어 JSONL 로 낸다(읽기 전용).

사용법: consume_new.py <topic> <offset_state_file> [--max N]
- offset_state_file: {"0": next_offset, "1": ...} 형태(없으면 0부터).
- 파티션별로 off..high_watermark 를 최대 --max(기본 200)개까지 읽어
  {"partition":p,"offset":o,"value":<원문 문자열 또는 객체>} 한 줄씩 stdout 으로 낸다.
- **상태 파일을 스스로 갱신하지 않는다.** 호출자가 처리 후 원하는 만큼 전진시킨다.
  (처리 실패 시 전진하지 않으면 다음 폴에서 다시 읽혀 최소 1회 전달이 보장된다.)

consume_all.sh(전체 읽기, O(n)) 를 대체해 매 폴 비용을 새 레코드 수에 비례하게 만든다.
"""
from __future__ import annotations

import json
import os
import subprocess
import sys

BROKERS = os.environ.get("RPK_BROKERS", "127.0.0.1:9092")


def _run(cmd):
    return subprocess.run(cmd, capture_output=True,
                          env=dict(os.environ, RPK_BROKERS=BROKERS))


def partition_hw(topic: str) -> dict[str, int]:
    p = _run(["rpk", "topic", "describe", topic, "--format", "json"])
    try:
        data = json.loads(p.stdout.decode() or "[]")
        return {str(x["partition"]): int(x["high_watermark"]) for x in data[0]["partitions"]}
    except Exception:
        return {}


def load_offsets(path: str) -> dict[str, int]:
    try:
        with open(path) as f:
            d = json.load(f)
        return {str(k): int(v) for k, v in d.items()}
    except Exception:
        return {}


def decode_stream(text: str) -> list[dict]:
    """rpk 는 pretty JSON 을 여러 줄로 낸다. 연속 JSON 객체를 차례로 파싱한다."""
    dec = json.JSONDecoder()
    out, i, n = [], 0, len(text)
    while i < n:
        while i < n and text[i] in " \t\r\n":
            i += 1
        if i >= n:
            break
        try:
            obj, end = dec.raw_decode(text, i)
        except ValueError:
            break
        i = end
        if isinstance(obj, dict):
            out.append(obj)
    return out


def main() -> int:
    if len(sys.argv) < 3:
        print("usage: consume_new.py <topic> <offset_state_file> [--max N]", file=sys.stderr)
        return 2
    topic = sys.argv[1]
    off_path = sys.argv[2]
    mx = 200
    if "--max" in sys.argv:
        try:
            mx = int(sys.argv[sys.argv.index("--max") + 1])
        except Exception:
            pass

    hw = partition_hw(topic)
    if not hw:
        return 0
    offs = load_offsets(off_path)
    for part in sorted(hw, key=lambda x: int(x)):
        start = offs.get(part, 0)
        high = hw[part]
        if high <= start:
            continue
        take = min(high - start, mx)
        p = _run(["rpk", "topic", "consume", topic, "-p", part, "-o", str(start),
                  "-n", str(take), "--format", "json"])
        for rec in decode_stream(p.stdout.decode() or ""):
            line = {"partition": int(part), "offset": rec.get("offset"),
                    "value": rec.get("value")}
            sys.stdout.write(json.dumps(line, ensure_ascii=False) + "\n")
    return 0


if __name__ == "__main__":
    sys.exit(main())
