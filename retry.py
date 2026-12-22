"""메일 발송에 실패한 사람의 몫을 기억해 다음 실행 때 다시 보낸다.

사람마다 받는 공고가 달라서, 한 명이 실패했다고 전원에게 다시 보내면 중복 메일이 된다.
메일 주소가 들어가므로 공개 저장소에 올라가는 postings.json 이 아니라
NAS 에만 남는 .cache 에 둔다.
"""

from __future__ import annotations

import json
from pathlib import Path

FILE = Path(".cache/mail_retry.json")


def load() -> dict:
    try:
        d = json.loads(FILE.read_text(encoding="utf-8"))
        return d if isinstance(d, dict) else {}
    except Exception:  # noqa: BLE001
        return {}


def save(data: dict) -> None:
    try:
        FILE.parent.mkdir(parents=True, exist_ok=True)
        FILE.write_text(json.dumps(data, ensure_ascii=False), encoding="utf-8")
    except Exception as e:  # noqa: BLE001
        print(f"[mail] 재발송 목록을 저장하지 못함: {e}")
