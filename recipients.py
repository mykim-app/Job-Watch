"""탭별 메일 수신 주소를 구한다.

관리자 페이지(admin.html)에서 바꾼 주소가 Supabase 에 저장되고,
NAS 는 실행할 때마다 그것을 읽어 온다. 우선순위는 다음과 같다.

 1) Supabase (관리자 페이지에서 저장한 값)
      - 탭이 '발송 중지' 로 저장돼 있으면 보내지 않는다
      - 주소가 비어 있으면 아래 .env 기본값을 쓴다
 2) 마지막으로 성공한 Supabase 값 (.cache/recipients.json) — Supabase 가 잠깐 안 될 때
 3) .env 기본값
      - MAIL_TO            전산·통신직(it) 탭
      - MAIL_TO_ADMIN      일반 행정직(admin) 탭  (MAIL_TO_<탭이름> 형태)

Supabase 연결에 필요한 .env 항목
  SUPABASE_ANON_KEY     keepalive 에서 쓰는 것과 같은 키
  MAIL_CONFIG_TOKEN     설정 SQL 을 실행하면 jw_secrets 표에 만들어지는 값
  SUPABASE_URL          (선택) 기본값은 아래 DEFAULT_URL

주소마다 받을 지역을 고를 수 있다(prefs). 고르지 않은 주소는 전국이다.

두 값 중 하나라도 없으면 Supabase 는 건드리지 않고 .env 기본값만 쓴다.
"""

from __future__ import annotations

import json
import os
import re
from pathlib import Path

import requests

import regions

DEFAULT_URL = "https://vewmmndhipvazzmttzzr.supabase.co"
CACHE_FILE = Path(".cache/recipients.json")
_EMAIL = re.compile(r"^[^@\s,;<>]+@[^@\s,;<>]+\.[^@\s,;<>]+$")


def split_addrs(text, log=None) -> list[str]:
    """쉼표·세미콜론·줄바꿈·공백으로 나뉜 주소 문자열을 목록으로 만든다."""
    out: list[str] = []
    items = text if isinstance(text, (list, tuple)) else re.split(r"[,;\s]+", str(text or ""))
    for raw in items:
        a = str(raw).strip().strip("<>").strip()
        if not a:
            continue
        if not _EMAIL.match(a):
            if log:
                log(f"[mail] 메일 주소 형식이 아니라 건너뜀: {a}")
            continue
        if a.lower() not in {x.lower() for x in out}:
            out.append(a)
    return out


def _env_default(tab: str, log=None) -> list[str]:
    own = split_addrs(os.environ.get(f"MAIL_TO_{tab.upper()}", ""), log)
    if own:
        return own
    if tab == "it":
        return split_addrs(os.environ.get("MAIL_TO", ""), log)
    return []


def clean_prefs(raw) -> dict:
    """{소문자 주소: {"regions": [...], "unknown": bool}}. 모양이 이상하면 전국으로 본다."""
    out = {}
    for addr, v in (raw.items() if isinstance(raw, dict) else []):
        if isinstance(v, dict) and isinstance(v.get("regions"), list):
            out[str(addr).lower()] = {"regions": regions.clean(v["regions"]),
                                      "unknown": v.get("unknown") is not False}
    return out


def _fetch_remote(log) -> dict | None:
    """Supabase 에서 {탭: {"emails": [...], "enabled": bool}} 을 읽는다. 안 되면 None."""
    key = os.environ.get("SUPABASE_ANON_KEY", "").strip()
    token = os.environ.get("MAIL_CONFIG_TOKEN", "").strip()
    if not key or not token:
        return None
    base = (os.environ.get("SUPABASE_URL") or DEFAULT_URL).rstrip("/")
    r = requests.post(
        f"{base}/rest/v1/rpc/jw_get_recipients",
        json={"p_token": token},
        headers={"apikey": key, "Content-Type": "application/json"},
        timeout=25,
    )
    if r.status_code != 200:
        raise RuntimeError(f"HTTP {r.status_code} {r.text[:120]}")
    out = {}
    for row in r.json() or []:
        tab = str(row.get("tab", "")).strip()
        if tab:
            out[tab] = {"emails": split_addrs(row.get("emails") or [], log),
                        "enabled": bool(row.get("enabled", True)),
                        "prefs": clean_prefs(row.get("prefs"))}
    return out


def _read_cache() -> dict | None:
    try:
        return json.loads(CACHE_FILE.read_text(encoding="utf-8"))
    except Exception:  # noqa: BLE001
        return None


def _write_cache(data: dict) -> None:
    try:
        CACHE_FILE.parent.mkdir(parents=True, exist_ok=True)
        CACHE_FILE.write_text(json.dumps(data, ensure_ascii=False), encoding="utf-8")
    except Exception:  # noqa: BLE001
        pass


def load(tab_keys, log) -> dict:
    """{탭: {"emails": [...], "prefs": {...}, "from": 어디서 왔는지}}

    emails 가 비면 보내지 않는다. prefs 에 없는 주소는 전국이다.
    """
    remote, origin = None, "env"
    try:
        remote = _fetch_remote(log)
        if remote is not None:
            origin = "관리자 설정"
            _write_cache(remote)
    except Exception as e:  # noqa: BLE001
        log(f"[mail] 수신 주소 설정을 못 읽음 ({type(e).__name__}: {str(e)[:100]})")
        remote = _read_cache()
        if remote:
            origin = "마지막 관리자 설정"
            log("[mail] 마지막으로 읽은 관리자 설정을 사용합니다")
        else:
            log("[mail] .env 의 기본 주소를 사용합니다")

    out = {}
    for tab in tab_keys:
        default = _env_default(tab, log)
        r = (remote or {}).get(tab)
        if r is None:
            out[tab] = {"emails": default, "from": ".env 기본값"}
        elif not r["enabled"]:
            out[tab] = {"emails": [], "from": f"{origin}(발송 중지)"}
        elif r["emails"]:
            out[tab] = {"emails": r["emails"], "from": origin,
                        "prefs": clean_prefs(r.get("prefs"))}
        else:
            out[tab] = {"emails": default, "from": ".env 기본값(관리자 설정이 비어 있음)"}
    return out
