"""나라일터 — 공무원·공공기관 경력채용 공고.

일반 HTML 목록이라 그대로 읽는다. 인증키가 필요 없다.
목록이 10건씩만 나오므로 키워드별로 나눠서 조회한다.

목록에는 고용형태와 지역이 없다. 필터를 통과한 공고만 상세를 열어(enrich)
채용직급·고용형태·근무지역을 채운 뒤 main.py 가 한 번 더 거른다.
"""

from __future__ import annotations

import json
import re
from pathlib import Path
from urllib.parse import quote

import requests
from bs4 import BeautifulSoup

import regions

from .base import Posting, parse_ymd, request, squeeze

BASE = "https://www.gojobs.go.kr"
LIST_URL = BASE + "/apmList.do"
VIEW_URL = BASE + "/apmView.do"
LABEL = "나라일터"

HEADERS = {
    "User-Agent": "Mozilla/5.0 (compatible; job-watch/1.0)",
    "Accept-Language": "ko-KR,ko;q=0.9",
}

# javascript:fn_apmView('020', '302196') 에서 뒤 숫자가 공고 번호
_VIEW_ID = re.compile(r"fn_apmView\(\s*'[^']*'\s*,\s*'(\d+)'\s*\)")


CACHE_FILE = Path(".cache/gojobs_detail.json")
# 상세 본문 앞부분과 첨부파일 이름에서 찾는 고용형태
_EMP = re.compile(r"비정규직|정규직|일반직|무기계약직|무기계약|공무직|기간제|계약직|임기제|정원\s?외")
_COUNT = re.compile(r"\s*\d+\s*명")


def _detail(html_text: str) -> dict | None:
    """상세 표에서 {"hire": 채용직급·고용형태, "region": 근무지역}. 표가 없으면 None."""
    soup = BeautifulSoup(html_text, "lxml")
    table = next((t for t in soup.select("table")
                  if any("채용직급" in th.get_text() for th in t.select("th"))), None)
    if table is None:
        return None
    cells, body = {}, ""
    for tr in table.select("tr"):
        name = ""
        for c in tr.find_all(["th", "td"], recursive=False):
            text = squeeze(c.get_text(" ", strip=True))
            if c.name == "th":
                name = text
            elif name:
                cells[name], name = text, ""
            else:
                body = body or text              # 이름표 없는 칸이 본문이다
    grade = [squeeze(x) for x in _COUNT.split(cells.get("채용직급", "")) if squeeze(x)]
    found = _EMP.findall(" ".join([cells.get("첨부파일", ""), body[:1200]]))
    hire = list(dict.fromkeys(grade + [squeeze(x) for x in found]))
    area = cells.get("근무지역", "")
    return {"hire": " / ".join(hire)[:120], "region": ",".join(regions.find(area)) or area[:40]}


def enrich(posts: list[Posting], cfg: dict, log) -> None:
    """공고들의 고용형태·지역을 상세에서 채운다. 한 번 본 공고는 다시 열지 않는다."""
    try:
        cache = json.loads(CACHE_FILE.read_text(encoding="utf-8"))
    except Exception:  # noqa: BLE001
        cache = {}
    session = requests.Session()
    looked = 0
    for p in posts:
        no = p.url.rsplit("empmnsn=", 1)[-1]
        if not no.isdigit():
            continue
        if no not in cache and looked < int(cfg.get("max_detail", 80)):
            looked += 1
            try:
                r = request(session, "GET", VIEW_URL, log, f"나라일터 상세 {no}", tries=2,
                            delay=float(cfg.get("delay", 1.2)), params={"empmnsn": no},
                            headers=HEADERS, timeout=40)
                r.encoding = r.apparent_encoding or "utf-8"
                got = _detail(r.text)
            except Exception as e:  # noqa: BLE001
                log(f"  나라일터 상세 {no} 못 읽음: {type(e).__name__}")
                got = None
            if got:                              # 못 읽은 것은 적지 않고 다음에 다시 본다
                cache[no] = got
        if no in cache:
            p.hire_type = cache[no]["hire"]
            p.region = cache[no]["region"]
    try:
        CACHE_FILE.parent.mkdir(parents=True, exist_ok=True)
        if len(cache) > 3000:
            cache = dict(list(cache.items())[-1500:])
        CACHE_FILE.write_text(json.dumps(cache, ensure_ascii=False), encoding="utf-8")
    except Exception:  # noqa: BLE001
        pass
    if looked:
        log(f"  나라일터 고용형태 확인 {looked}건")


def _list_table(soup: BeautifulSoup):
    """머리글에 '공고명' 이 있는 표를 찾는다."""
    for t in soup.select("table"):
        heads = " ".join(x.get_text(strip=True) for x in t.select("th"))
        if "공고명" in heads and t.select("tbody tr"):
            return t
    return None


def fetch(cfg: dict, log) -> list[Posting]:
    max_pages = int(cfg.get("max_pages", 3))
    delay = float(cfg.get("delay", 1.2))
    keywords = list(cfg.get("query_keywords") or [""])
    for h in (cfg.get("_hints") or {}).values():          # 탭이 더 요청한 검색어
        for kw in h.get("query_keywords") or []:
            if kw not in keywords:
                keywords.append(kw)
    session = requests.Session()

    seen: set[str] = set()
    out: list[Posting] = []

    for kw in keywords:
        for page in range(1, max_pages + 1):
            params = {
                "menuNo": "401",
                "mngrMenuYn": "N",
                "selMenuNo": "400",
                "pageIndex": page,
            }
            if kw:
                params["searchKeyword"] = kw

            try:
                r = request(session, "GET", LIST_URL, log, f"나라일터 '{kw}' {page}p",
                            delay=delay, params=params, headers=HEADERS, timeout=40)
                r.encoding = r.apparent_encoding or "utf-8"
                soup = BeautifulSoup(r.text, "lxml")
            except Exception as e:  # noqa: BLE001
                log(f"나라일터 '{kw}' {page}p 조회 실패: {e}")
                break

            table = _list_table(soup)
            if table is None:
                break

            rows = table.select("tbody tr")
            if not rows:
                break

            for tr in rows:
                tds = tr.select("td")
                if len(tds) < 5:
                    continue

                link = tds[1].select_one("a")
                title = squeeze(link.get_text()) if link else squeeze(tds[1].get_text())
                if not title:
                    continue

                url = ""
                if link:
                    m = _VIEW_ID.search(link.get("href", ""))
                    if m:
                        url = f"{VIEW_URL}?empmnsn={m.group(1)}"
                key = url or title
                if key in seen:
                    continue
                seen.add(key)

                out.append(
                    Posting(
                        source="gojobs",
                        source_label=LABEL,
                        org=squeeze(tds[2].get_text()),
                        title=title,
                        url=url,
                        start_date=parse_ymd(tds[3].get_text()),
                        end_date=parse_ymd(tds[4].get_text()),
                    )
                )

            if len(rows) < 10:
                break

    log(f"나라일터: {len(out)}건 수집")
    return out
