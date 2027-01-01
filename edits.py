"""관리자 페이지에서 고친 공고 내용을 수집 결과 위에 덮어쓴다.

수집기는 실행할 때마다 공고를 새 값으로 덮어쓰므로, 고친 값은 따로 보관했다가
매번 마지막에 다시 얹는다. 원래 값은 공고의 orig 에 남겨 둔다.

 - 실행 시작  revert() : 저장된 공고를 수집 원본으로 되돌린다 (필터·중복 판정은 원본으로 한다)
 - 합친 뒤    apply()  : 수정 내용을 얹는다 (store.merge 안에서 마감 정리 직전에 부른다)

공고에 붙는 표시
  orig     {항목: 수집 원본 값}. 고친 항목만 들어 있다
  hidden   "edit" 관리자가 숨김 / "closed" 고친 마감일이 지남. 화면과 메일에서 뺀다.
           기록까지 지우면 다음 실행 때 다시 신규로 잡히므로 남겨 둔다
  edit_id  수정 기록의 uid. 올린 곳에서 제목을 바꿔 공고 uid 가 달라져도 이어진다
"""

from __future__ import annotations

import os
import re
from datetime import date

import requests

from collectors.base import Posting, squeeze

MANUAL = "manual"
TEXT = {"org": 100, "title": 300, "hire_type": 100, "region": 100}   # 항목: 최대 글자 수


def clean_fields(raw, tab_keys) -> dict:
    """쓸 수 있는 값만 남긴다. 모양이 이상한 항목은 수집 원본을 그대로 쓴다."""
    out: dict = {}
    for k, v in (raw.items() if isinstance(raw, dict) else []):
        if k == "tabs":
            picked = [t for t in tab_keys if isinstance(v, list) and t in v]
            if picked:
                out[k] = picked
        elif not isinstance(v, str):
            continue
        elif k in TEXT:
            v = squeeze(v)[:TEXT[k]]
            if v or k not in ("org", "title"):
                out[k] = v
        elif k == "url":
            v = v.strip()
            if not v or re.match(r"https?://[^\s\"'<>]+$", v, re.I):
                out[k] = v
        elif k in ("start_date", "end_date"):
            try:
                out[k] = date.fromisoformat(v).isoformat() if v else ""
            except ValueError:
                pass
    return out


def _fetch() -> list | None:
    key = os.environ.get("SUPABASE_ANON_KEY", "").strip()
    token = os.environ.get("MAIL_CONFIG_TOKEN", "").strip()
    if not key or not token:
        return None
    from recipients import DEFAULT_URL
    base = (os.environ.get("SUPABASE_URL") or DEFAULT_URL).rstrip("/")
    r = requests.post(f"{base}/rest/v1/rpc/jw_get_posting_edits", json={"p_token": token},
                      headers={"apikey": key, "Content-Type": "application/json"}, timeout=25)
    if r.status_code != 200:
        raise RuntimeError(f"HTTP {r.status_code} {r.text[:120]}")
    rows = r.json()
    if not isinstance(rows, list):
        raise RuntimeError("응답 형식이 다름")
    return rows


def _from_saved(existing: dict) -> dict:
    """저장된 공고에 남은 표시로 지난번 수정 내용을 되살린다."""
    out = {}
    for p in existing.get("postings", []):
        if p.get("source") == MANUAL:
            out[p["uid"]] = {"kind": "new", "hidden": False, "fields": {
                k: p.get(k) for k in (*TEXT, "url", "start_date", "end_date", "tabs")}}
        elif p.get("edit_id"):
            out[p["edit_id"]] = {"kind": "edit", "hidden": p.get("hidden") == "edit",
                                 "fields": {k: p.get(k) for k in p.get("orig") or {}}}
    return out


def load(existing: dict, tab_keys, log) -> dict:
    """{uid: {"kind", "hidden", "fields"}}. 못 읽으면 지난번에 반영한 내용을 유지한다."""
    try:
        rows = _fetch()
    except Exception as e:  # noqa: BLE001
        log(f"[공고 수정] 설정을 못 읽어 지난번 수정 내용을 유지합니다 ({type(e).__name__}: {str(e)[:100]})")
        rows = None
    if rows is None:
        got = _from_saved(existing)
    else:
        got = {str(r["uid"]): r for r in rows if isinstance(r, dict) and r.get("uid")}
    return {uid: {"kind": r.get("kind") or "edit", "hidden": bool(r.get("hidden")),
                  "fields": clean_fields(r.get("fields"), tab_keys)}
            for uid, r in got.items()}


def revert(existing: dict) -> None:
    for p in existing.get("postings", []):
        tabs = set(p.get("tabs") or [])
        orig = p.pop("orig", None) or {}
        p.update(orig)
        p.pop("hidden", None)
        if "tabs" in orig:      # 탭을 고쳤다 되돌려도 이미 알린 탭에서 다시 신규가 되지 않게
            p["known_tabs"] = sorted(tabs | set(orig["tabs"] or []))


def edit_of(p: dict, edits: dict) -> tuple[str, dict | None]:
    for key in (p.get("edit_id"), p["uid"]):
        if key and key in edits and edits[key]["kind"] == "edit":
            return key, edits[key]
    return "", None


def manual_postings(edits: dict) -> list[dict]:
    """관리자 페이지에서 직접 등록한 공고"""
    out = []
    for uid, e in edits.items():
        f = e["fields"]
        if e["kind"] != "new" or not (f.get("org") and f.get("title") and f.get("tabs")):
            continue
        d = Posting(source=MANUAL, source_label="직접 등록", **{"url": "", **f}).to_dict()
        out.append(dict(d, uid=uid))
    return out


def apply(postings: list[dict], edits: dict, today: str) -> None:
    for p in postings:
        key, e = edit_of(p, edits)
        if not e:
            p.pop("edit_id", None)
            continue
        p["edit_id"] = key
        changed = {k: v for k, v in e["fields"].items() if v != p.get(k)}
        if changed:
            p["orig"] = {k: p.get(k) for k in changed}
            p.update(changed)
        if e["hidden"]:
            p["hidden"] = "edit"
        elif "end_date" in changed and p["end_date"] and p["end_date"] < today:
            p["hidden"] = "closed"
