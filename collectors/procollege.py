"""전문대학포털(procollege.kr) 교직원채용 게시판 — 전문대학 직원 채용.

채용구분을 '직원(bTmp3=2)'으로 좁혀서 조회한다. 교수 초빙 공고는 제외된다.
인증키가 필요 없다.

제목에 직무가 없는 공고("○○대학교 직원 채용 공고")가 많고 목록에 마감일도 없다.
그래서 최근 글은 상세 본문을 한 번 열어 모집분야와 접수 마감일을 읽는다.
찾는 낱말은 대학교직원신문(uman.py)과 같다.
"""

from __future__ import annotations

import json
import re
from datetime import date, timedelta
from pathlib import Path

import requests
from bs4 import BeautifulSoup

from .base import Posting, parse_ymd, request, squeeze
from .uman import _AFTER, _deadline, _groups, _has_any

BASE = "https://www.procollege.kr"
LIST_URL = BASE + "/web/board/8321.do"
LABEL = "전문대학포털"

HEADERS = {
    "User-Agent": "Mozilla/5.0 (Windows NT 10.0; Win64; x64) Chrome/126.0",
    "Accept-Language": "ko-KR,ko;q=0.9",
    "Referer": LIST_URL,
}

_IDX = re.compile(r"fn_goView\(\s*'(\d+)'\s*\)")


# 제목의 "(접수마감 12.27,목)" — 물결표가 없는 표기
_TITLE_END = re.compile(r"마감\s*[:]?\s*(\d{1,2}\s*[./]\s*\d{1,2})")
# 제목 끝에 직무가 적힌 경우 "(회계)"
_TITLE_JOB = re.compile(r"\((?!접수)[가-힣]+\)\s*$")
CACHE_FILE = Path(".cache/procollege_detail.json")
_FULL = re.compile(r"(20\d{2})\s*[년.\-/]\s*(\d{1,2})\s*[월.\-/]\s*(\d{1,2})")
_SHORT = re.compile(r"[~∼～-]\s*(\d{1,2})\s*[월./]\s*(\d{1,2})")


def _body_deadline(text: str) -> str:
    """본문의 '접수기간 … 까지' 에서 마감일을 읽는다. 확실하지 않으면 빈 문자열."""
    for m in re.finditer(r"(?:접\s*수|공\s*모|모\s*집|제\s*출)\s*(?:기\s*간|일\s*시|일\s*정)", text):
        part = text[m.end():m.end() + 110]
        days = _FULL.findall(part)
        if not days:
            continue
        try:
            first = date(*map(int, days[0]))
            last = date(*map(int, days[1])) if len(days) > 1 else None
            if last is None:                     # "2026. 12. 28. ~ 1. 5." 처럼 해를 뺀 경우
                s = _SHORT.search(part[part.find(days[0][0]) + 8:])
                if not s:
                    continue
                last = date(first.year, int(s.group(1)), int(s.group(2)))
                if last < first:
                    last = last.replace(year=first.year + 1)
            if 0 <= (last - first).days <= 120:
                return last.isoformat()
        except ValueError:
            continue
    # 표 안에 "2026.12.31.(목) 부터 2027.01.10.(일) 24:00 까지" 로만 적은 경우
    m = re.search(_FULL.pattern + r"[^~]{0,20}?부터.{0,6}?" + _FULL.pattern + r".{0,20}?까지", text)
    if m:
        try:
            return date(*map(int, m.groups()[3:])).isoformat()
        except ValueError:
            pass
    return ""


def _detail(html_text: str, groups: list[dict]) -> dict:
    box = BeautifulSoup(html_text, "lxml").select_one(".boardView .txt")
    if box is None:
        raise ValueError("본문 칸을 찾지 못함")
    text = squeeze(box.get_text(" ", strip=True).replace("\xa0", " "))
    m = _AFTER.search(text, 1500)
    head = text[:m.start() if m else 6000]
    return {"labels": [g["label"] for g in groups if _has_any(head, g["words"], g["stops"])],
            "end": _body_deadline(text), "blank": len(text) < 60}


def _fill(out, cfg, session, log, delay) -> int:
    """최근 글의 직무 분류와 마감일을 채운다."""
    groups = _groups(cfg)
    today = date.today()
    cutoff = (today - timedelta(days=int(cfg.get("detail_days", 35)))).isoformat()
    try:
        cache = json.loads(CACHE_FILE.read_text(encoding="utf-8"))
    except Exception:  # noqa: BLE001
        cache = {}
    looked = 0
    for p in out:
        t = _TITLE_END.search(p.title)
        p.end_date = _deadline(f"~{t.group(1)}" if t else p.title,
                               date.fromisoformat(p.start_date) if p.start_date else today)
        labels = [g["label"] for g in groups if _has_any(p.title, g["title_words"], [])]
        m = re.search(r"idx=(\d+)", p.url)
        if m and p.start_date >= cutoff and not (p.end_date and p.end_date < today.isoformat()):
            no = m.group(1)
            if no not in cache and looked < int(cfg.get("max_detail", 40)):
                looked += 1
                try:
                    r = request(session, "GET", p.url, log, f"전문대학포털 상세 {no}", tries=2,
                                delay=delay, headers=HEADERS, timeout=40)
                    r.encoding = r.apparent_encoding or "utf-8"
                    cache[no] = _detail(r.text, groups)
                except Exception as e:  # noqa: BLE001
                    log(f"  전문대학포털 상세 {no} 못 읽음: {type(e).__name__}")
            got = cache.get(no)
            if got:
                labels += [x for x in got["labels"] if x not in labels]
                p.end_date = p.end_date or got["end"]
                # 본문이 그림이나 첨부파일뿐이면 직무를 모른다. 놓치지 않게 모두 보여 준다
                if got.get("blank") and not labels and not _TITLE_JOB.search(p.title):
                    labels = [g["label"] for g in groups]
                    p.hire_type = "본문 없음 — 직무 확인 필요"
        p.ncs = ", ".join(labels)
    try:
        CACHE_FILE.parent.mkdir(parents=True, exist_ok=True)
        CACHE_FILE.write_text(json.dumps(cache, ensure_ascii=False), encoding="utf-8")
    except Exception:  # noqa: BLE001
        pass
    return looked


def fetch(cfg: dict, log) -> list[Posting]:
    page_unit = int(cfg.get("page_unit", 50))
    max_pages = int(cfg.get("max_pages", 1))
    delay = float(cfg.get("delay", 1.2))

    session = requests.Session()
    seen: set[str] = set()
    out: list[Posting] = []

    for page in range(1, max_pages + 1):
        data = {
            "bTmp3": "2",          # 1=교수, 2=직원
            "pageUnit": str(page_unit),
            "pageIndex": str(page),
        }
        try:
            r = request(session, "POST", LIST_URL, log, f"전문대학포털 {page}p",
                        delay=delay, headers=HEADERS, data=data, timeout=40)
            r.encoding = r.apparent_encoding or "utf-8"
            soup = BeautifulSoup(r.text, "lxml")
        except Exception as e:  # noqa: BLE001
            log(f"전문대학포털 {page}p 조회 실패: {e}")
            break

        table = soup.select_one("table.tb01")
        rows = table.select("tbody tr") if table else []
        if not rows:
            break

        added = 0
        for tr in rows:
            tds = tr.select("td")
            if len(tds) < 7:
                continue

            link = tds[4].select_one("a")
            if link is None:
                continue
            m = _IDX.search(link.get("onclick", "") or "")
            idx = m.group(1) if m else ""
            if idx and idx in seen:
                continue
            if idx:
                seen.add(idx)

            title = squeeze(link.get_text())
            if not title:
                continue

            out.append(
                Posting(
                    source="procollege",
                    source_label=LABEL,
                    org=squeeze(tds[3].get_text()),
                    title=title,
                    url=f"{LIST_URL}?mode=view&idx={idx}&pageUnit={page_unit}" if idx else "",
                    start_date=parse_ymd(tds[6].get_text()),
                    region=squeeze(tds[2].get_text()),
                    hire_type="직원",
                )
            )
            added += 1

        if added == 0 or len(rows) < page_unit:
            break

    looked = _fill(out, cfg, session, log, delay) if cfg.get("check_detail", True) else 0
    log(f"전문대학포털: {len(out)}건 수집 (본문 확인 {looked}건)")
    return out
