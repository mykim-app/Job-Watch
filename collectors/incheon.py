"""인천일자리플랫폼 공공 채용정보(incheon.go.kr/jobs).

인천 지역 공공기관 공고가 모이는 곳이다. 인증키가 필요 없다.

이 게시판 검색은 제목·기관명만 훑어서, 제목에 직렬이 없으면 검색으로 못 찾는다.
대신 상세 페이지에 공고 본문 전문이 실려 있어서, 대학교직원신문과 같은 방식으로
본문을 열어 전산 관련 모집분야인지 확인한다. 한 번 확인한 글은 .cache 에 남긴다.
탭(일반 행정직 등)이 자기 낱말을 요청하면(cfg["_hints"]) 같은 본문에서 그 분야도 확인한다.

정보제공처가 나라일터·잡알리오인 공고가 많아 다른 수집처와 겹친다.
겹치는 건 교차 중복 제거로 한쪽만 남는다.

목록의 날짜 칸에는 마감일만 있는 공고와 시작일·마감일이 함께 있는 공고가 섞여 있다.
반드시 이름표를 보고 읽는다. 앞의 날짜를 그냥 읽으면 시작일이 마감일로 들어간다.

목록은 등록 최신순이고 since_days(30일)보다 오래된 공고만 나올 때까지 넘긴다.
건수로 끊으면 공고가 몰리는 연말연시에 기간 안의 공고를 놓친다.
"""

from __future__ import annotations

import json
import re
from datetime import date, timedelta
from pathlib import Path

import requests
from bs4 import BeautifulSoup

from .base import Posting, request, squeeze

BASE = "https://www.incheon.go.kr"
LIST_URL = BASE + "/jobs/main/recruit/public/list.do"
VIEW_URL = BASE + "/jobs/main/recruit/public/view.do"
LABEL = "인천일자리플랫폼"

HEADERS = {
    "User-Agent": "Mozilla/5.0 (Windows NT 10.0; Win64; x64) Chrome/126.0",
    "Accept-Language": "ko-KR,ko;q=0.9",
    "Referer": LIST_URL,
}

CACHE_FILE = Path(".cache/incheon_detail2.json")
_SN = re.compile(r"rcrut_info_sn=(\d+)")

DEFAULT_IT_WORDS = [
    "전산", "전자계산", "정보화", "정보통신", "정보시스템", "정보보안", "정보보호",
    "네트워크", "서버", "데이터베이스", "소프트웨어", "전산실", "IT", "ICT",
]
# 안내문에 흔히 섞이는 말. 이것만으로는 전산 공고로 보지 않는다
DEFAULT_IT_STOP = ["전산접수", "전산등록", "인터넷 접수", "온라인 접수",
                   "정보통신부", "과학기술정보통신부", "방송통신대",
                   "개인정보처리방침", "개인정보 처리방침", "개인정보처리", "개인정보 처리",
                   "개인정보보호법", "개인정보 보호법", "개인정보보호", "개인정보 보호",
                   "채용정보시스템", "징계정보시스템", "정보보호법"]

# 본문이 끝나고 페이지 하단 링크가 시작되는 지점.
# 여기를 안 자르면 '채용정보시스템', '개인정보처리방침' 같은 링크에 전부 걸린다.
BODY_END = ["제 1유형", "이 페이지에서 제공하는", "자료관리담당자", "저작권보호정책"]


def _dates(tr) -> tuple[str, str]:
    """목록 한 줄에서 (시작일, 마감일). 이름표가 없으면 빈 문자열."""
    text = tr.get_text(" ", strip=True)

    def pick(name: str) -> str:
        m = re.search(name + r"\s*(\d{4})[-.](\d{2})[-.](\d{2})", text)
        return "-".join(m.groups()) if m else ""

    return pick("시작일"), pick("마감일")


def _clean(text) -> str:
    """새 글 표시(화면 낭독용 글자)가 이름 뒤에 붙어 오는 것을 뗀다."""
    return re.sub(r"\s*새로운 글\s*$", "", squeeze(text))


def _load_cache() -> dict:
    try:
        return json.loads(CACHE_FILE.read_text(encoding="utf-8"))
    except Exception:  # noqa: BLE001
        return {}


def _save_cache(cache: dict) -> None:
    try:
        CACHE_FILE.parent.mkdir(parents=True, exist_ok=True)
        if len(cache) > 4000:
            cache = dict(list(cache.items())[-2000:])
        CACHE_FILE.write_text(json.dumps(cache, ensure_ascii=False), encoding="utf-8")
    except Exception:  # noqa: BLE001
        pass


def _has_any(text: str, words, stops) -> bool:
    for w in stops:
        text = text.replace(w, "")
    for w in words:
        if w.lower() in ("it", "ict"):
            if re.search(rf"(?<![A-Za-z]){w}(?![A-Za-z])", text, re.I):
                return True
        elif w in text:
            return True
    return False


def _body_text(session, sn, title, log, delay) -> str | None:
    """공고 본문(하단 링크 앞까지)을 읽는다. 읽지 못하면 None."""
    try:
        r = request(session, "GET", VIEW_URL, log, f"인천 상세 {sn}", tries=2,
                    delay=delay, params={"rcrut_info_sn": sn},
                    headers=HEADERS, timeout=40)
        text = BeautifulSoup(r.text, "lxml").get_text(" ", strip=True)
    except Exception as e:  # noqa: BLE001
        log(f"  인천 상세 {sn} 못 읽음: {type(e).__name__}")
        return None

    anchor = squeeze(title)[:14]
    i = text.find(anchor) if anchor else -1
    if i < 0:
        i = 0
    ends = [text.find(m, i) for m in BODY_END]
    ends = [e for e in ends if e > i]
    j = min(ends) if ends else i + 5000
    return text[i:j]


def _past(page_rows: list[dict], cutoff: str) -> bool:
    """이 쪽이 조회 기간을 지났는지. 시작일이 모두 기간 전이고, 시작일 없는 진행중 공고도 없어야 한다."""
    starts = [r["start"] for r in page_rows if r["start"]]
    today = date.today().isoformat()
    return bool(starts) and max(starts) < cutoff and \
        all(r["start"] or (r["end"] and r["end"] < today) for r in page_rows)


def _groups(cfg: dict) -> list[dict]:
    """확인할 분야 목록. 기본은 정보통신, 탭이 요청하면 그 분야가 더해진다."""
    groups = [{
        "label": "정보통신",
        "title_words": cfg.get("it_words") or DEFAULT_IT_WORDS,
        "words": cfg.get("it_words") or DEFAULT_IT_WORDS,
        "stops": cfg.get("it_stop_words") or DEFAULT_IT_STOP,
    }]
    for tab, h in (cfg.get("_hints") or {}).items():
        words = h.get("words")
        if not words:
            continue
        groups.append({
            "label": h.get("ncs_label") or tab,
            "title_words": h.get("title_words") or words,
            "words": words,
            "stops": h.get("stop_words") or [],
        })
    return groups


def _cached(cache: dict, sn: str) -> dict:
    """캐시 값을 {분야: bool} 로 읽는다. 옛 형식(bool)은 정보통신 결과로 본다."""
    v = cache.get(sn)
    if isinstance(v, dict):
        return v
    if isinstance(v, bool):
        return {"정보통신": v}
    return {}


def fetch(cfg: dict, log) -> list[Posting]:
    max_pages = int(cfg.get("max_pages", 60))
    delay = float(cfg.get("delay", 1.2))
    check_detail = bool(cfg.get("check_detail", True))
    max_detail = int(cfg.get("max_detail", 40))
    groups = _groups(cfg)
    today = date.today().isoformat()
    cutoff = (date.today() - timedelta(days=int(cfg.get("since_days", 30)))).isoformat()

    session = requests.Session()
    rows = []
    seen: set[str] = set()
    past = pages = 0
    done = False

    for page in range(1, max_pages + 1):
        try:
            r = request(session, "GET", LIST_URL, log, f"인천일자리 {page}p",
                        delay=delay, headers=HEADERS, timeout=40,
                        params={"page": page, "srchSort": "regist_DESC"})
            soup = BeautifulSoup(r.text, "lxml")
        except Exception as e:  # noqa: BLE001
            log(f"인천일자리플랫폼 {page}p 실패: {type(e).__name__}")
            break

        links = soup.select(".pubPolicies_name a")
        if not links:
            done = True
            break
        pages = page

        added = 0
        for a in links:
            m = _SN.search(a.get("href", "") or "")
            if not m:
                continue
            sn = m.group(1)
            if sn in seen:
                continue
            seen.add(sn)

            title = _clean(a.get_text())
            if not title:
                continue

            tr = a.find_parent("tr")
            org, start, end = "", "", ""
            if tr:
                o = tr.select_one(".pubPolicies_org")
                org = _clean(o.get_text()) if o else ""
                start, end = _dates(tr)

            rows.append({"sn": sn, "title": title, "org": org or "인천광역시",
                         "start": start, "end": end})
            added += 1

        if added == 0:
            done = True
            break
        # 시작일을 늦게 적은 공고가 섞일 수 있어 두 쪽 잇달아 기간을 지났을 때 멈춘다
        past = past + 1 if _past(rows[-added:], cutoff) else 0
        if past >= 2:
            done = True
            break

    if not rows:
        raise RuntimeError("목록에서 공고를 하나도 읽지 못함")
    log(f"  인천일자리 목록 {pages}쪽 {len(rows)}건 확인"
        + ("" if done else " — 조회 기간 끝까지 읽지 못함 (config 의 max_pages 확인)"))

    # 접수가 끝난 공고는 본문을 열 필요가 없다
    rows = [r for r in rows if not r["end"] or r["end"] >= today]
    # 기간보다 오래된 공고는 main.py 가 거르므로 본문을 열지 않는다
    rows = [r for r in rows if not r["start"] or r["start"] >= cutoff]

    cache = _load_cache()
    looked = 0
    out: list[Posting] = []
    counts = {g["label"]: 0 for g in groups}

    for r in rows:
        labels = [g["label"] for g in groups if _has_any(r["title"], g["title_words"], [])]
        todo = [g for g in groups if g["label"] not in labels]

        if todo and check_detail:
            known = _cached(cache, r["sn"])
            if any(g["label"] not in known for g in todo) and looked < max_detail:
                text = _body_text(session, r["sn"], r["title"], log, delay)
                looked += 1
                if text is not None:          # 읽지 못한 글은 기록하지 않고 다음에 다시 본다
                    known = {g["label"]: _has_any(text, g["words"], g["stops"]) for g in groups}
                    cache[r["sn"]] = known
            labels += [g["label"] for g in todo if known.get(g["label"])]
        if not labels:
            continue
        for lb in labels:
            counts[lb] += 1

        out.append(
            Posting(
                source="incheon",
                source_label=LABEL,
                org=r["org"],
                title=r["title"],
                url=f"{VIEW_URL}?rcrut_info_sn={r['sn']}",
                start_date=r["start"],
                end_date=r["end"],
                region="인천",
                ncs=", ".join(labels),
            )
        )

    _save_cache(cache)
    detail = " · ".join(f"{k} {v}건" for k, v in counts.items())
    log(f"인천일자리플랫폼: 진행중 {len(rows)}건 중 분야 일치 ({detail}) (본문 확인 {looked}건)")
    return out
