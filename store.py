"""이미 본 공고를 기억해서, 다음 날엔 신규만 남기는 저장소.

docs/data/postings.json 한 파일에 전부 담는다.
NAS 가 매일 이 파일을 갱신해서 GitHub 에 커밋한다.

자가 복구:
 1) 같은 공고(uid)가 오늘도 다시 수집되면, 마감일 등 필드가 통째로
    새 값으로 덮어써진다. 수집기 쪽 파싱 버그를 고쳤다면 그 공고가
    다음에 다시 수집되는 순간 저장된 값도 저절로 바로잡힌다.
 2) 다만 사이트 목록에서 밀려나 아예 재수집이 안 되면 위 방법으로는
    못 고친다. 그래서 "마지막으로 확인된 날(last_confirmed)"을 같이
    기록해두고, 마감일이 비어 있는(=상시채용으로 취급되는) 공고가
    OPEN_ENDED_GRACE_DAYS 이상 재확인되지 않으면 더는 목록에 없는
    것으로 보고 화면에서 정리한다. 파싱 실패로 마감일이 빈 채 영구히
    남는 것을 막기 위한 안전장치다.
    마감일이 정상적으로 찍힌 공고는 이 규칙과 무관하다 — 그쪽은 실제
    마감일이 지나야만 빠진다.
 3) 화면에 보이는 D-day 는 저장 당시 값이 아니라, 매번 오늘 날짜
    기준으로 다시 계산해서 저장한다. 며칠째 재수집이 안 된 공고라도
    D-day 표시는 항상 정확하다.

탭(전산·통신직 / 일반 행정직 …):
 - 공고마다 tabs 목록("it", "admin" …)을 달아 둔다. 탭 정보가 없는 옛 기록은 ["it"] 로 본다.
 - "신규" 는 탭마다 따로 센다. 이미 있던 공고가 새 탭에도 해당하게 되면
   (예: 전산 공고로 저장돼 있던 것이 행정 탭에도 걸림) 그 탭에서는 신규다.
 - 메일 대기 목록(pending)도 탭별이다. 옛 형식(목록)은 it 탭으로 읽는다.
"""

from __future__ import annotations

import json
import re
from datetime import date, timedelta
from pathlib import Path

import edits as edits_mod

DATA_FILE = Path("docs/data/postings.json")

# 마감일 없이(=상시채용 취급) 이 기간 이상 재확인 안 되면 화면에서 정리한다.
# 대부분의 수집처가 매번 사이트의 현재 목록을 그대로 훑으므로, 계속 안 잡힌다는 건
# 실제로 사이트에서 내려갔다는 뜻일 가능성이 높다. 다만 하루이틀 안 잡힌 것만으로
# 지우면 페이지 수 제한 등으로 인한 일시적 누락까지 지울 수 있어 넉넉히 잡는다.
OPEN_ENDED_GRACE_DAYS = 14


def load() -> dict:
    if not DATA_FILE.exists():
        return {"updated_at": "", "postings": []}
    try:
        return json.loads(DATA_FILE.read_text(encoding="utf-8"))
    except json.JSONDecodeError as e:
        # 빈 것으로 치고 넘어가면 모든 공고가 신규가 되어 메일이 몰려 나간다. 여기서 멈춘다.
        raise SystemExit(f"{DATA_FILE} 이 손상되어 중단합니다 ({e}). "
                         "GitHub 에서 이 파일의 History 를 열어 직전 내용으로 되돌리세요.")


def _recalc_dday(p: dict, today_d: date) -> None:
    end = p.get("end_date")
    if not end:
        p["d_day"] = None
        return
    try:
        p["d_day"] = (date.fromisoformat(end) - today_d).days
    except ValueError:
        p["d_day"] = None


DEFAULT_TAB = "it"


def tabs_of(p: dict) -> set:
    return set(p.get("tabs") or [DEFAULT_TAB])


def pending_by_tab(existing: dict) -> dict:
    """저장된 메일 대기 목록을 {탭: [uid …]} 로 돌려준다 (옛 형식은 it 탭)."""
    raw = existing.get("pending")
    if isinstance(raw, dict):
        return {k: list(v or []) for k, v in raw.items()}
    if isinstance(raw, list):
        return {DEFAULT_TAB: list(raw)}
    return {}


def _is_repost(a: dict, b: dict) -> bool:
    """기관·제목이 같아도 같은 수집처에서 마감일이 다르면 재공고(다른 공고)다."""
    return bool(a.get("source") == b.get("source") and a.get("end_date") and b.get("end_date")
                and a["end_date"] != b["end_date"])


def merge(existing: dict, fresh: list[dict], today: str, retention_days: int,
          drop_closed: bool = True, recheck=None, ended: dict | None = None,
          edits: dict | None = None) -> tuple[dict, dict, int]:
    """기존 데이터에 오늘 수집분을 합치고, (전체, 탭별 신규, 정리된 건수) 를 돌려준다.

    탭별 신규는 {탭: [공고 dict …]} 이다.
    recheck(공고) → 지금 설정으로도 남을 탭 목록. 제외어를 바꾸면 이미 저장된 공고에도 적용된다.
    ended = {uid: 마감일} 오늘 목록에서 이미 마감된 것으로 확인된 공고.
    edits = 관리자 페이지에서 고친 내용 (edits.load 의 결과). existing 은 edits.revert 를 거친 상태여야 한다.
    """
    edits = edits or {}
    manual = edits_mod.manual_postings(edits)
    fresh = fresh + manual
    manual_uids = {p["uid"] for p in manual}
    was_copy = {p["uid"] for p in existing.get("postings", []) if p.get("duplicate_of_other_source")}
    old_tabs = {p["uid"]: tabs_of(p) | set(p.pop("known_tabs", [])) for p in existing.get("postings", [])}
    # 직접 등록한 공고는 관리자 페이지에서 지우면 바로 빠진다
    by_uid = {p["uid"]: p for p in existing.get("postings", [])
              if p.get("source") != edits_mod.MANUAL or p["uid"] in manual_uids}
    fresh_uids = {item["uid"] for item in fresh}

    # 마감일을 못 읽어 상시채용으로 저장됐던 공고는, 마감이 확인되면 그 날짜로 바로잡는다
    for uid, end in (ended or {}).items():
        if uid in by_uid:
            by_uid[uid]["end_date"] = end

    # 올린 곳에서 제목을 고치면 식별값이 달라져 같은 글이 두 건이 된다. 주소(글번호)로 알아보고
    # 옛 기록을 새 기록으로 잇는다. 처음 본 날짜와 탭을 물려받아 다시 신규로 잡히지 않는다.
    by_url = {}
    for uid, p in by_uid.items():
        if uid not in fresh_uids and p.get("source") != edits_mod.MANUAL and re.search(r"\d{3,}", p.get("url") or ""):
            by_url[p["url"]] = uid
    for item in fresh:
        old = by_url.pop(item.get("url"), None) if item["uid"] not in manual_uids else None
        if old is None:
            continue
        prev = by_uid.pop(old)
        if item["uid"] not in by_uid:
            by_uid[item["uid"]] = dict(prev, uid=item["uid"])
            old_tabs[item["uid"]] = tabs_of(prev)
            if old in was_copy:
                was_copy.add(item["uid"])

    # old_tabs 는 위에서 이미 적어 뒀으므로, 여기서 뺀 탭이 나중에 신규로 잡히지 않는다
    if recheck:
        for uid, p in list(by_uid.items()):
            e = edits_mod.edit_of(p, edits)[1]
            if uid in manual_uids or (e and e["fields"].get("tabs")):
                continue                        # 관리자가 탭을 직접 정한 공고는 필터로 빼지 않는다
            p["tabs"] = recheck(p)
            if not p["tabs"]:
                del by_uid[uid]

    for item in fresh:
        item["last_confirmed"] = today
        if not item.get("tabs"):
            item["tabs"] = [DEFAULT_TAB]

        if item["uid"] in by_uid:
            # 이미 아는 공고 — 필드를 통째로 새 값으로 덮어쓴다.
            # (파싱 버그를 고친 뒤 이 공고가 다시 수집되면 여기서 저절로 바로잡힌다)
            kept = by_uid[item["uid"]]
            item["first_seen"] = kept.get("first_seen", today)
            if kept.get("edit_id"):
                item["edit_id"] = kept["edit_id"]
            by_uid[item["uid"]] = item
            continue

        item["first_seen"] = today
        by_uid[item["uid"]] = item

    # 오늘 재수집되지 않은 기존 기록은 last_confirmed 를 그대로 둔다
    # (한 번도 기록된 적 없으면 first_seen 으로 채워 넣는다 — 옛 데이터 호환용)
    for uid, p in by_uid.items():
        if uid not in fresh_uids and not p.get("last_confirmed"):
            p["last_confirmed"] = p.get("first_seen", today)

    cutoff = (date.fromisoformat(today) - timedelta(days=retention_days)).isoformat()
    postings = [p for p in by_uid.values() if p.get("first_seen", today) >= cutoff or p["uid"] in manual_uids]

    # 여러 수집처에서 들어온 같은 공고는 하나만 남긴다.
    # 먼저 발견한 쪽을 본체로 두고 나머지는 표시만 해서 화면에서 뺀다
    # (기록은 남겨야 나중에 다시 신규로 잡히지 않는다).
    # 겹치는 공고가 서로 다른 탭에 걸렸다면 본체가 두 탭에 모두 나오도록 합쳐 준다.
    # 같은 제목의 재공고는 본체를 따로 둔다. 안 그러면 앞 공고에 가려 알림이 안 간다.
    primary: dict[str, list] = {}
    # 이미 알린 공고가 먼저다. 같은 날 다른 수집처에서 뒤늦게 잡힌 쪽이 본체가 되면 두 번 알리게 된다.
    for p in sorted(postings, key=lambda x: (x["uid"] not in manual_uids, x["uid"] not in old_tabs,
                                             x["uid"] in was_copy, x.get("first_seen", ""), x.get("source", ""))):
        c = p.get("cross_uid")
        if not c:
            continue
        heads = primary.setdefault(c, [])
        same = [h for h in heads if not _is_repost(h, p)]
        if same:
            # 재공고가 여럿이면 마감일이 같은 쪽에 붙인다
            head = next((h for h in same if h.get("end_date") == p.get("end_date")), same[0])
            p["duplicate_of_other_source"] = True
            if head["uid"] not in manual_uids:      # 직접 등록한 공고는 관리자가 고른 탭 그대로 둔다
                head["tabs"] = sorted(tabs_of(head) | tabs_of(p))
        else:
            heads.append(p)
            p.pop("duplicate_of_other_source", None)

    edits_mod.apply(postings, edits, today)

    today_d = date.fromisoformat(today)
    removed = 0

    if drop_closed:
        before = len(postings)
        # 마감일이 실제로 지난 공고는 뺀다 (마감 당일까지는 남긴다)
        # 관리자가 고친 마감일만 지났으면 숨긴 채 남긴다. 지우면 다음 수집 때 신규로 되살아난다
        def _source_end(p: dict) -> str:
            return (p.get("orig") or {}).get("end_date", p.get("end_date")) or ""

        postings = [p for p in postings if not (p.get("end_date") and p["end_date"] < today
                                                and (not p.get("hidden") or "" < _source_end(p) < today))]
        removed += before - len(postings)

        # 마감일이 비어 있는(=상시채용 취급) 공고가 오래 재확인 안 되면 정리한다.
        # 실제 상시채용이면 사이트가 계속 보여줄 테니 매번 재확인되어 안 지워진다.
        def _stale(p: dict) -> bool:
            if p["uid"] in manual_uids:
                return False
            if p.get("end_date") and not (p.get("hidden") and not _source_end(p)):
                return False
            lc = p.get("last_confirmed") or p.get("first_seen") or today
            try:
                gone = (today_d - date.fromisoformat(lc)).days
            except ValueError:
                return False
            return gone > OPEN_ENDED_GRACE_DAYS

        before = len(postings)
        postings = [p for p in postings if not _stale(p)]
        removed += before - len(postings)

    for p in postings:
        _recalc_dday(p, today_d)
        if not p.get("tabs"):
            p["tabs"] = [DEFAULT_TAB]

    # 탭별 신규: 처음 보는 공고이거나, 이미 있던 공고가 새 탭에 해당하게 된 경우
    new_by_tab: dict[str, list[dict]] = {}
    for p in postings:
        if p.get("duplicate_of_other_source") or p.get("hidden"):
            continue
        prev = old_tabs.get(p["uid"])
        added = tabs_of(p) if prev is None else (tabs_of(p) - prev)
        for t in sorted(added):
            new_by_tab.setdefault(t, []).append(p)

    postings.sort(key=lambda p: (p.get("first_seen", ""), p.get("org", "")), reverse=True)

    return {"updated_at": "", "postings": postings}, new_by_tab, removed


def save(payload: dict, updated_at: str) -> None:
    payload["updated_at"] = updated_at
    DATA_FILE.parent.mkdir(parents=True, exist_ok=True)
    # 쓰다가 전원이 꺼져도 파일이 반쪽이 되지 않게, 다 쓴 뒤 이름을 바꾼다
    tmp = DATA_FILE.with_suffix(".tmp")
    tmp.write_text(json.dumps(payload, ensure_ascii=False, indent=1), encoding="utf-8")
    tmp.replace(DATA_FILE)
