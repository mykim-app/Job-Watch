#!/usr/bin/env python3
"""하루 세 번 실행 — 수집 → 탭별 필터 → 중복 제거 → 저장 → 탭별 메일."""

from __future__ import annotations

import importlib
import os
import sys
from datetime import datetime, timedelta, timezone

import yaml

import notify
import recipients
import regions
import retry
import store
import workday
from collectors.base import FAILED_REQUESTS, Posting
from filters import excluded_reason, is_public_org, match, match_open, tab_filters

KST = timezone(timedelta(hours=9))

# (config 의 sources 키, collectors 모듈명, 로그에 쓸 이름)
# 파일이 없거나 오류가 나도 그 출처만 건너뛰고 나머지는 계속 수집한다.
COLLECTORS = [
    ("alio", "alio", "잡알리오(API)"),
    ("alio_web", "alio_web", "잡알리오(웹)"),
    ("cleaneye", "cleaneye", "클린아이"),
    ("gojobs", "gojobs", "나라일터"),
    ("procollege", "procollege", "전문대학포털"),
    ("uman", "uman", "대학교직원신문"),
    ("seoul", "seoul", "서울일자리포털"),
    ("seoul_notice", "seoul_notice", "서울시 채용공고"),
    ("incheon", "incheon", "인천일자리플랫폼"),
    ("saramin", "saramin", "사람인"),
    ("worknet", "worknet", "고용24"),
]

# 거르지 않은 목록을 통째로 돌려주는 곳. 0건이면 사이트 구조가 바뀐 것으로 본다.
NEVER_EMPTY = {"alio_web", "cleaneye", "gojobs", "procollege"}


def log(msg: str) -> None:
    print(f"  {msg}", flush=True)


def main() -> int:
    cfg = yaml.safe_load(open("config.yaml", encoding="utf-8"))
    f = cfg.get("filters", {})
    sources = cfg.get("sources", {})

    # 탭: 설정에 없으면 예전처럼 전산·통신직 한 개만 쓴다
    tabs_cfg = cfg.get("tabs") or {"it": {"label": "전산·통신직"}}
    tabs = {k: (v or {}) for k, v in tabs_cfg.items() if (v or {}).get("enabled", True)}
    tab_f = {k: tab_filters(f, v) for k, v in tabs.items()}
    label_of = {k: v.get("label", k) for k, v in tabs.items()}

    def hints_for(source_key: str) -> dict:
        """탭이 이 수집처에 따로 요청한 조회 조건 {탭: {...}}"""
        got = {}
        for tk, tc in tabs.items():
            h = (tc.get("source_hints") or {}).get(source_key)
            if isinstance(h, dict) and h:
                got[tk] = h
        return got

    now = datetime.now(KST)
    today = now.date().isoformat()
    cutoff = (now.date() - timedelta(days=int(cfg.get("lookback_days", 5)))).isoformat()

    print(f"[{now:%Y-%m-%d %H:%M} KST] 수집 시작")

    raw: list[Posting] = []
    enrichers = {}
    failed: list[str] = []

    for key, module_name, label in COLLECTORS:
        conf = sources.get(key)
        if not (isinstance(conf, dict) and conf.get("enabled")):
            continue
        try:
            mod = importlib.import_module(f"collectors.{module_name}")
        except Exception as e:  # noqa: BLE001
            log(f"{label}: 수집기 파일을 못 읽어 건너뜀 — {type(e).__name__}: {e}")
            failed.append(label)
            continue
        try:
            FAILED_REQUESTS.clear()
            got = mod.fetch(dict(conf, _hints=hints_for(key)), log)
            raw += got
            if hasattr(mod, "enrich"):
                enrichers[key] = (mod, conf)
            # 상세 한두 건은 다음 실행에서 다시 보므로 목록 실패만 센다
            lost = [t for t in FAILED_REQUESTS if "상세" not in t]
            if lost or (key in NEVER_EMPTY and not got):
                log(f"{label}: 일부를 읽지 못함 — " + (", ".join(lost[:3]) or "목록이 비어 있음"))
                failed.append(label)
        except Exception as e:  # noqa: BLE001
            log(f"{label}: 수집 중 오류로 건너뜀 — {type(e).__name__}: {e}")
            failed.append(label)

    for board in sources.get("html_boards", []) or []:
        if not board.get("enabled"):
            continue
        name = board.get("name", board.get("key", "게시판"))
        try:
            from collectors import html_board
            raw += html_board.fetch(board, log)
        except Exception as e:  # noqa: BLE001
            log(f"{name}: 수집 중 오류로 건너뜀 — {type(e).__name__}: {e}")
            failed.append(name)

    if not raw:
        print("수집된 공고가 0건입니다. 인증키와 설정을 확인하세요.")

    # ── 필터
    drop_closed = bool(cfg.get("drop_closed", True))
    closed = 0
    kept: list[dict] = []

    # 특정 수집처가 왜 0건인지 볼 때 쓴다. config 의 diagnose 에 수집처 키를 넣으면
    # 단계별 탈락 수와 예시를 로그에 남긴다.
    diagnose = set(cfg.get("diagnose") or [])
    n_samples = int(cfg.get("diagnose_samples", 8))
    stats: dict = {}
    samples: dict = {}

    def note(src, stage, post):
        if src not in diagnose:
            return
        st = stats.setdefault(src, {})
        st[stage] = st.get(stage, 0) + 1
        if stage != "통과":
            box = samples.setdefault(src, {}).setdefault(stage, [])
            if len(box) < n_samples:
                box.append(f"[{post.org[:18]}] {post.title[:40]}"
                           + (f" · 고용형태 {post.hire_type}" if post.hire_type else "")
                           + (f" · 직종 {post.ncs[:18]}" if post.ncs else ""))
    # 목록에 고용형태가 없는 곳은, 통과할 공고만 상세를 열어 채운 뒤 아래에서 다시 거른다
    for key, (mod, conf) in enrichers.items():
        todo = [p for p in raw if p.source == key
                and not (p.start_date and p.start_date < cutoff)
                and not (p.end_date and p.end_date < today)
                and any(match(p, tf)[0] for tf in tab_f.values())]
        try:
            mod.enrich(todo, conf, log)
        except Exception as e:  # noqa: BLE001
            log(f"{key}: 상세 확인 실패 {type(e).__name__}: {e}")

    kept_by_tab = {k: 0 for k in tabs}
    seen_now = {p.uid: p for p in raw}
    ended = {p.uid: p.end_date for p in raw if p.end_date and p.end_date < today}

    for post in raw:
        hits_by_tab: dict[str, list] = {}
        first_reason = None
        for tk, tf in tab_f.items():
            ok, hits = match(post, tf)
            rule = (tf.get("open_sources") or {}).get(post.source)
            if rule and not ok:
                # 전산·통신직이 아니어도 지정한 고용형태면 담는다 (대학교직원신문 등)
                ok, hits = match_open(post, tf, rule)
            if ok:
                hits_by_tab[tk] = hits
            elif first_reason is None:
                first_reason = excluded_reason(post, tf) or "직무 키워드 없음"
        if not hits_by_tab:
            note(post.source, first_reason or "직무 키워드 없음", post)
            continue
        # 사람인·고용24·서울일자리포털은 민간이 대부분이라 기관명으로 한 번 더 거른다
        if post.source in ("saramin", "worknet", "seoul") and not is_public_org(post, f):
            note(post.source, "기관명 조건 불일치", post)
            continue
        # 접수 시작일을 모르는 곳(HTML 게시판 등)은 날짜로 자르지 않는다
        if post.start_date and post.start_date < cutoff:
            note(post.source, f"{cfg.get('lookback_days', 30)}일보다 오래됨", post)
            continue
        # 접수가 이미 끝난 공고는 받지 않는다 (마감일이 없으면 상시채용으로 보고 남김)
        if drop_closed and post.end_date and post.end_date < today:
            closed += 1
            note(post.source, "접수 마감됨", post)
            continue
        post.tabs = list(hits_by_tab)
        post.matched = list(dict.fromkeys(h for hs in hits_by_tab.values() for h in hs))
        for tk in post.tabs:
            kept_by_tab[tk] += 1
        note(post.source, "통과", post)
        kept.append(post.to_dict())

    for src in sorted(diagnose):
        st = stats.get(src)
        if not st:
            print(f"  [진단] {src}: 수집된 공고가 없습니다")
            continue
        총 = sum(st.values())
        print(f"  [진단] {src} {총}건 → " +
              ", ".join(f"{k} {v}건" for k, v in sorted(st.items(), key=lambda x: -x[1])))
        for stage, box in (samples.get(src) or {}).items():
            if stage == "직무 키워드 없음":
                continue                      # 대부분이 여기라 예시가 의미 없다
            print(f"    · {stage} 예시")
            for line in box:
                print(f"        {line}")

    by_source = {}
    for k in kept:
        by_source[k["source_label"]] = by_source.get(k["source_label"], 0) + 1
    if by_source:
        detail = ", ".join(f"{n} {c}건" for n, c in
                           sorted(by_source.items(), key=lambda x: -x[1]))
        print(f"  출처별 통과: {detail}")

    first = True
    for tk in tabs:
        print(f"{label_of[tk]} 필터 통과: {kept_by_tab[tk]}건"
              + (f" (마감 지난 공고 {closed}건 제외)" if closed and first else ""))
        first = False

    # ── 중복 제거 & 저장
    existing = store.load()
    keep_days = int(os.environ.get("KEEP_DAYS") or cfg.get("retention_days", 365))

    def recheck(p: dict) -> list:
        """저장된 공고가 지금 설정으로도 남을 탭. 꺼 둔 탭은 건드리지 않는다."""
        post = Posting(**{k: v for k, v in p.items() if k in Posting.__dataclass_fields__})
        fresh = seen_now.get(p["uid"])          # 이번에 새로 알게 된 고용형태로도 본다
        return [t for t in sorted(store.tabs_of(p))
                if t not in tab_f
                or (match(post, tab_f[t])[0]
                    and not (fresh and excluded_reason(fresh, tab_f[t])))
                or post.source in (tab_f[t].get("open_sources") or {})]

    merged, new_by_tab, expired = store.merge(
        existing, kept, today, keep_days, drop_closed, recheck, ended
    )
    if expired:
        print(f"보관 목록에서 마감된 공고 {expired}건 정리")
    merged["failed_sources"] = failed
    merged["tabs"] = [{"key": k, "label": label_of[k]} for k in tabs]

    new_total = {p["uid"] for lst in new_by_tab.values() for p in lst}
    print(f"신규 공고: {len(new_total)}건 / 보관 중: {len(merged['postings'])}건 "
          f"(보관 {keep_days}일)")
    for tk in tabs:
        for p in new_by_tab.get(tk, []):
            print(f"  + [{label_of[tk]}] [{p.get('source_label')}] {p.get('org')} — {p.get('title')}")

    if failed:
        print(f"⚠ 수집 실패한 곳: {', '.join(failed)} (나머지는 정상 수집됨)")

    # ── 메일: 근무일에만 보낸다. 주말·공휴일에 찾은 공고는 다음 근무일로 넘긴다.
    #    탭마다 따로 센다. 수신 주소도 탭마다 다르다(관리자 페이지에서 바꾼다).
    workdays_only = bool((cfg.get("mail") or {}).get("workdays_only", True))
    old_pending = store.pending_by_tab(existing)
    pending = {
        tk: list(dict.fromkeys(old_pending.get(tk, []) + [p["uid"] for p in new_by_tab.get(tk, [])]))
        for tk in tabs
    }
    by_uid = {p["uid"]: p for p in merged["postings"]}

    ok_day, reason = (True, "")
    if workdays_only:
        ok_day, reason = workday.is_workday(now.date(), log)

    merged["pending"] = {}
    if not ok_day:
        merged["pending"] = pending
        print(f"오늘은 {reason}이라 발송하지 않습니다. 대기 "
              + ", ".join(f"{label_of[t]} {len(u)}건" for t, u in pending.items())
              + " → 다음 근무일에 함께 보냅니다.")
    else:
        to_send_by_tab = {
            tk: [by_uid[u] for u in uids
                 if u in by_uid and not by_uid[u].get("duplicate_of_other_source")
                 and tk in store.tabs_of(by_uid[u])]
            for tk, uids in pending.items()
        }
        # 지난번 발송에 실패한 사람 몫 {탭: {주소: [uid …]}} — NAS 의 .cache 에만 둔다
        failed_before = retry.load()
        need = [t for t in tabs if to_send_by_tab.get(t) or failed_before.get(t)]
        who = recipients.load(need, log) if need else {}

        # 같은 공고가 다른 수집처에도 있으면 그쪽 지역 칸을 빌려 쓴다 (나라일터는 지역이 없다)
        lent = {}
        for p in merged["postings"]:
            if p.get("region") and p.get("cross_uid"):
                lent.setdefault(p["cross_uid"], p["region"])

        def with_region(p):
            return p if p.get("region") else dict(p, region=lent.get(p.get("cross_uid"), ""))

        failed_now: dict = {}
        for tk in tabs:
            items = to_send_by_tab.get(tk, [])
            name = label_of[tk]
            old_fail = failed_before.get(tk, {})
            if not items and not old_fail:
                print(f"[mail:{name}] 보낼 신규 공고가 없습니다")
                continue
            carried = len(items) - len(new_by_tab.get(tk, []))
            if carried > 0:
                print(f"[mail:{name}] 지난 휴일에 밀린 {carried}건을 함께 보냅니다")
            conf = who.get(tk, {})
            addrs, prefs = conf.get("emails", []), conf.get("prefs") or {}
            if not addrs:
                print(f"[mail:{name}] 수신 주소가 없어 발송하지 않습니다 "
                      f"({conf.get('from', '')}) — 관리자 페이지에서 주소를 넣으세요")
                continue
            print(f"[mail:{name}] 수신 설정: {conf['from']} · {len(addrs)}명")

            # 한 사람씩 따로 보낸다. 서로 주소가 보이지 않고, 한 명이 실패해도 나머지는 간다
            for addr in addrs:
                pr = prefs.get(addr.lower()) or {}
                pick, unk = pr.get("regions") or [], pr.get("unknown", True)
                redo = [by_uid[u] for u in old_fail.get(addr.lower(), [])
                        if u in by_uid and by_uid[u] not in items]
                mine = [p for p in redo + items if regions.wanted(with_region(p), pick, unk)]
                if not mine:
                    print(f"[mail:{name}] {addr}: 선택 지역({regions.label(pick)}) 신규 없음 — 보내지 않음")
                    continue
                sent = notify.send(mine, today, os.environ.get("SITE_URL", ""), label=name,
                                   to_addrs=[addr], tab=tk, area=regions.label(pick) if pick else "")
                if not sent:
                    failed_now.setdefault(tk, {})[addr.lower()] = [p["uid"] for p in mine]
        retry.save(failed_now)

    store.save(merged, now.strftime("%Y-%m-%d %H:%M"))
    return 0


if __name__ == "__main__":
    sys.exit(main())
