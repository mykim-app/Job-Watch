"""잡알리오 웹사이트(job.alio.go.kr) 직접 조회.

공공데이터포털 API(apis.data.go.kr)가 막히는 환경을 위한 대체 경로다.
호스트가 다르고, 인증키가 필요 없다.

NCS 직무를 '정보통신(R600020)'으로 지정해 조회하므로,
제목에 '전산'이 없는 공고("○○공사 하반기 신입직원 채용" 등)도 잡힌다.

탭(일반 행정직 등)이 자기 NCS 코드를 요청하면(cfg["_hints"]) 그 코드도 따로 조회한다.
같은 공고가 여러 분류에 걸리면 한 건으로 합치고 분류 이름을 모두 달아 준다.

목록의 고용형태는 '비정규직 외 1' 처럼 줄여서 나온다. 나머지가 정규직인지
청년인턴인지 알 수 없으므로, 이 표시가 붙은 공고만 상세를 열어 실제 고용형태로
바꿔 넣는다. 한 번 확인한 공고는 .cache 에 남겨 다시 열지 않는다.
"""

from __future__ import annotations

import json
import re
from datetime import date, timedelta
from pathlib import Path

import requests
from bs4 import BeautifulSoup

import regions

from .base import Posting, request, squeeze

BASE = "https://job.alio.go.kr"
LIST_URL = BASE + "/recruit.do"
VIEW_URL = BASE + "/recruitview.do"
LABEL = "잡알리오"

HEADERS = {
    "User-Agent": "Mozilla/5.0 (Windows NT 10.0; Win64; x64) Chrome/126.0",
    "Accept-Language": "ko-KR,ko;q=0.9",
    "Referer": LIST_URL,
}

CACHE_FILE = Path(".cache/alio_employment.json")
REGION_CACHE = Path(".cache/alio_region2.json")

_IDX = re.compile(r"idx=(\d+)")
_MULTI = re.compile(r"외\s*\d+")
# 상세 페이지의 "고용형태 비정규직,정규직 대체인력여부 ..." 구간
_EMP = re.compile(r"고용형태\s*(.*?)\s*(?:대체인력여부|근무지|급여정보)")
# "2026.08.27" 또는 "26.09.11 D-14"
_YMD4 = re.compile(r"(\d{4})[.\-/](\d{1,2})[.\-/](\d{1,2})")
_YMD2 = re.compile(r"(\d{2})[.\-/](\d{1,2})[.\-/](\d{1,2})")


def _date(text) -> str:
    t = squeeze(text)
    m = _YMD4.search(t)
    if m:
        y, mo, d = m.groups()
    else:
        m = _YMD2.search(t)
        if not m:
            return ""
        y, mo, d = m.groups()
        y = "20" + y
    try:
        return date(int(y), int(mo), int(d)).isoformat()
    except ValueError:
        return ""


def _load_cache(path: Path = CACHE_FILE) -> dict:
    try:
        return json.loads(path.read_text(encoding="utf-8"))
    except Exception:  # noqa: BLE001
        return {}


def _save_cache(cache: dict, path: Path = CACHE_FILE) -> None:
    try:
        path.parent.mkdir(parents=True, exist_ok=True)
        if len(cache) > 4000:
            cache = dict(list(cache.items())[-2000:])
        path.write_text(json.dumps(cache, ensure_ascii=False), encoding="utf-8")
    except Exception:  # noqa: BLE001
        pass


def _real_region(text: str, brief: str) -> str:
    """상세의 '근무지' 뒤에 나열된 지역. 목록의 '외 N' 과 개수가 맞을 때만 믿는다."""
    want = int(_MULTI.search(brief).group(0).split("외")[1]) + 1
    for m in re.finditer(r"근무지(?:역)?\s*[:：]?\s*", text):
        # 지역 이름이 이어지는 데까지만 자른다 (뒤 문장에 나온 지역을 줍지 않게)
        run = re.match(r"(?:[가-힣·]{2,8}\s*[,/]\s*)+[가-힣·]{2,8}", text[m.end():m.end() + 300])
        got = regions.find(run.group(0)) if run else []
        # 해외 근무가 함께 있으면 개수에 넣어 센다 (지역 선택에는 해외가 없다)
        if got and len(got) + ("해외" in run.group(0)) == want:
            return ",".join(got)
    return ""


def _detail(session, idx, log, delay) -> tuple[str, str] | None:
    """상세 페이지의 (실제 고용형태, 본문 글). 못 읽으면 None."""
    try:
        r = request(session, "GET", VIEW_URL, log, f"잡알리오 상세 {idx}", tries=2,
                    delay=delay, params={"idx": idx}, headers=HEADERS, timeout=40)
        text = BeautifulSoup(r.text, "lxml").get_text(" ", strip=True)
    except Exception as e:  # noqa: BLE001
        log(f"  잡알리오 상세 {idx} 못 읽음: {type(e).__name__}")
        return None
    m = _EMP.search(text)
    return (squeeze(m.group(1))[:60] if m else ""), text


def _add_label(p: Posting, label: str) -> None:
    if label and label not in p.ncs:
        p.ncs = f"{p.ncs}, {label}" if p.ncs else label


def _scan(codes, label, max_pages, s_date, e_date, delay, log, out, by_idx):
    """NCS 코드 묶음 하나를 조회해 out 에 쌓는다. 같은 공고는 분류 이름만 보탠다."""
    # 잡알리오는 같은 세션에서 조회를 반복하면 직전 조건을 기억한다. 조회마다 새 세션으로 시작한다.
    session = requests.Session()
    try:
        request(session, "GET", LIST_URL, log, f"잡알리오(웹) 첫 접속 [{label}]",
                delay=delay, headers=HEADERS, timeout=40)
    except Exception as e:  # noqa: BLE001
        log(f"잡알리오(웹) [{label}]: 첫 접속 실패 — {e}")
        return session, 0

    got = 0
    for page in range(1, max_pages + 1):
        data = [("pageNo", str(page)), ("s_date", s_date), ("e_date", e_date)]
        data += [("detail_code", c) for c in codes]

        try:
            r = request(session, "POST", LIST_URL, log, f"잡알리오(웹) [{label}] {page}p",
                        delay=delay, headers=HEADERS, data=data, timeout=40)
            r.encoding = r.apparent_encoding or "utf-8"
            soup = BeautifulSoup(r.text, "lxml")
        except Exception as e:  # noqa: BLE001
            log(f"잡알리오(웹) [{label}] {page}p 조회 실패: {e}")
            break

        table = soup.select_one("table.type_03")
        rows = table.select("tbody tr") if table else []
        if not rows:
            break

        added = 0
        for tr in rows:
            tds = tr.select("td")
            if len(tds) < 8:
                continue

            link = tds[2].select_one("a")
            m = _IDX.search(link.get("href", "") if link else "")
            idx = m.group(1) if m else ""
            if idx and idx in by_idx:
                _add_label(by_idx[idx], label)       # 다른 분류에서 이미 잡힌 공고
                added += 1
                continue

            title = squeeze(tds[2].get_text())
            if not title:
                continue

            p = Posting(
                source="alio",
                source_label=LABEL,
                org=squeeze(tds[3].get_text()),
                title=title,
                url=f"{VIEW_URL}?idx={idx}" if idx else "",
                start_date=_date(tds[6].get_text()),
                end_date=_date(tds[7].get_text()),
                hire_type=squeeze(tds[5].get_text()),
                region=squeeze(tds[4].get_text()).split("\n")[0],
                ncs=label,      # 분류가 확실하므로 키워드 필터를 통과시킨다
            )
            if idx:
                by_idx[idx] = p
            out.append(p)
            got += 1
            added += 1

        if added == 0 or len(rows) < 10:
            break
    return session, got


def fetch(cfg: dict, log) -> list[Posting]:
    max_pages = int(cfg.get("max_pages", 12))
    codes = cfg.get("ncs_codes") or ["R600020"]      # R600020 = 정보통신
    since_days = int(cfg.get("since_days", 30))
    delay = float(cfg.get("delay", 1.2))
    resolve_multi = bool(cfg.get("resolve_multi_employment", True))
    max_detail = int(cfg.get("max_detail", 30))

    today = date.today()
    s_date = (today - timedelta(days=since_days)).strftime("%Y.%m.%d")
    e_date = today.strftime("%Y.%m.%d")

    # (분류 이름, NCS 코드, 최대 쪽수): 기본은 정보통신, 탭이 요청하면 그 분류도 조회
    groups = [("정보통신", list(codes), max_pages)]
    for tab, h in (cfg.get("_hints") or {}).items():
        hc = h.get("ncs_codes")
        if hc:
            groups.append((h.get("ncs_label") or tab, list(hc), int(h.get("max_pages", max_pages))))
            max_detail = max(max_detail, int(h.get("max_detail", max_detail)))

    # 분야를 '보건·의료' 등으로 올린 사무직·일반직 공고가 있다. 분야 없이 최근 목록도 훑고,
    # 여기서만 나온 공고는 분류가 없으므로 제목에 직무 글자가 있을 때만 통과한다.
    if int(cfg.get("scan_pages", 0)):
        groups.append(("", [], int(cfg["scan_pages"])))

    out: list[Posting] = []
    by_idx: dict[str, Posting] = {}
    session = None
    for label, gcodes, gpages in groups:
        session, got = _scan(gcodes, label, gpages, s_date, e_date, delay, log, out, by_idx)
        if len(groups) > 1:
            log(f"  잡알리오(웹) [{label or '그 밖의 분야'}] {got}건")
    if session is None or not out:
        if session is not None:
            log("잡알리오(웹): 0건 수집")
        return out

    # ── '비정규직 외 1', '서울 외 3' 처럼 줄여 쓴 것은 상세를 열어 실제 값으로 바꾼다.
    #    상세는 공고당 한 번만 열고 결과를 적어 둔다. 고용형태가 급한 것부터 연다.
    resolved = 0
    if resolve_multi:
        emp_cache, reg_cache = _load_cache(), _load_cache(REGION_CACHE)

        def short_region(p):
            return bool(_MULTI.search(p.region)) and not regions.of_posting({"region": p.region})[1]

        for p in sorted(out, key=lambda x: 0 if _MULTI.search(x.hire_type) else 1):
            idx = p.url.rsplit("idx=", 1)[-1]
            if not idx.isdigit() or not p.ncs:
                continue
            need_emp = bool(_MULTI.search(p.hire_type))
            need_reg = short_region(p)
            if (need_emp and idx not in emp_cache) or (need_reg and idx not in reg_cache):
                if resolved < max_detail:
                    resolved += 1
                    got = _detail(session, idx, log, delay)
                    if got:
                        if need_emp and got[0]:      # 못 읽은 것은 적지 않고 다음에 다시 본다
                            emp_cache[idx] = got[0]
                        if need_reg:
                            reg_cache[idx] = _real_region(got[1], p.region)
            if need_emp and emp_cache.get(idx):
                p.hire_type = emp_cache[idx]
            if need_reg and reg_cache.get(idx):
                p.region = reg_cache[idx]
        _save_cache(emp_cache)
        _save_cache(reg_cache, REGION_CACHE)

    log(f"잡알리오(웹): {len(out)}건 수집" +
        (f" (상세 확인 {resolved}건)" if resolved else ""))
    return out
