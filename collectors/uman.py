"""대학교직원신문(uman.kr) [직원]채용 게시판 — 4년제·전문대 교직원 채용.

사립대 공고가 모이는 거의 유일한 곳이다. 인증키가 필요 없다.
해외 IP 는 서버가 403 으로 막으므로 국내(NAS)에서만 동작한다.

제목에 직종이 안 드러나는 공고가 많다("○○대학교 정규직원 채용 공고").
그래서 제목에 직무 관련 말이 없으면 상세 본문을 열어 모집분야를 확인한다.
한 번 확인한 글은 .cache 에 적어두고 다시 열지 않는다.

확인하는 분야는 기본이 '정보통신'이고, 탭(일반 행정직 등)이 자기 낱말을 요청하면
(cfg["_hints"]) 그 분야도 같은 본문에서 한꺼번에 확인한다. 본문은 한 번만 연다.

목록에 마감일 칸이 없는 대신 제목 끝에 "(~09. 13(일) 17:00)" 처럼 적혀 있어서
거기서 마감일을 뽑아 쓴다. 못 뽑으면 상시로 취급해 화면 정렬에서 맨 뒤로 간다.
"""

from __future__ import annotations

import json
import re
from datetime import date, timedelta
from pathlib import Path

import requests
from bs4 import BeautifulSoup

from .base import Posting, dedupe_title, request, squeeze

BASE = "https://www.uman.kr"
LIST_URL = BASE + "/board/index.html"
BOARD_ID = "talk4"          # [직원]채용
LABEL = "대학교직원신문"

HEADERS = {
    "User-Agent": "Mozilla/5.0 (Windows NT 10.0; Win64; x64) Chrome/126.0",
    "Accept-Language": "ko-KR,ko;q=0.9",
    "Referer": f"{LIST_URL}?id={BOARD_ID}",
}

_NO = re.compile(r"[?&]no=(\d+)")

# "~09. 13(일)" / "~26.09.02" / "~.08.31.(월)" / "~ 9. 3.(목)" / "~09.. 28.(월)" 등
# 구분자(점·하이픈·공백)가 한 개든 여러 개든, 순서만 맞으면 마감일로 인정한다.
# (일부 공고는 "~09.. 28." 처럼 점이 두 번 찍히는 등 표기가 일정하지 않다)
# "~12, 24,(목)" / "~11/26" 처럼 쉼표나 빗금을 쓰는 곳도 있다.
_DEADLINE = re.compile(r"(?:~|\((?=\s*['’‘]\d{2}[.,/;]))[.,/;\-\s'’‘!]*((?:\d{1,4}[.,/;\-\s]+){0,2}\d{1,2})")

# 목록 등록일 칸: "2026-08-25" 또는 당일이면 "16:56:22"
_YMD = re.compile(r"(\d{4})[.\-/](\d{1,2})[.\-/](\d{1,2})")
_HMS = re.compile(r"^\d{1,2}:\d{2}(:\d{2})?$")

CACHE_FILE = Path(".cache/uman_detail2.json")

# 상세 본문에서 찾을 전산 관련 말.
# '홈페이지'·'정보처리' 는 "홈페이지 참조", "개인정보처리방침" 같은 안내문에도
# 흔해서 오탐이 크므로 뺐다 (인천일자리플랫폼에서 같은 문제를 확인했다).
DEFAULT_IT_WORDS = [
    "전산", "전자계산", "정보화", "정보통신", "정보시스템", "정보보안", "정보보호",
    "네트워크", "서버", "데이터베이스", "소프트웨어", "전산실", "IT", "ICT",
]
# 본문에 이게 있으면 전산 공고로 보지 않는다 (안내문에 흔히 섞이는 말)
DEFAULT_IT_STOP = [
    "전산접수", "전산등록", "인터넷 접수", "온라인 접수",
    "개인정보처리방침", "개인정보 처리방침", "개인정보처리", "개인정보 처리",
    "개인정보보호법", "개인정보 보호법", "개인정보보호", "개인정보 보호",
    "사무용 소프트웨어", "전산회계", "전산관련 자격", "전산 관련 자격", "IT 관련 자격", "IT관련 자격",
]


def _posted(text, today: date) -> str:
    t = squeeze(text)
    m = _YMD.search(t)
    if m:
        try:
            return date(int(m.group(1)), int(m.group(2)), int(m.group(3))).isoformat()
        except ValueError:
            return ""
    if _HMS.match(t):            # 시각만 있으면 오늘 올라온 글
        return today.isoformat()
    return ""


def _deadline(title: str, today: date, posted: str = "") -> str:
    """제목의 마감일. 연도가 안 적혀 있으면 글이 올라온 날(posted)을 기준으로 정한다."""
    m = _DEADLINE.search(title)
    if not m:
        return ""
    nums = [int(x) for x in re.findall(r"\d+", m.group(1))]
    try:
        # 맨 앞이 올해 전후의 연도일 때만 연도로 본다.
        # "~12. 24. 14:00" 의 12 를 2012년으로 읽지 않기 위해서다.
        if len(nums) == 3 and nums[0] % 100 in range(today.year % 100 - 1, today.year % 100 + 2) \
                and nums[0] > 12:
            return date(2000 + nums[0] % 100, nums[1], nums[2]).isoformat()
        if len(nums) < 2:
            return ""
        mo, dd = nums[0], nums[1]
        # 오늘을 기준으로 하면 새해에 작년 12월 마감을 올해 12월로 잘못 읽는다
        base = date.fromisoformat(posted) if posted else today
        d = date(base.year, mo, dd)
        if (d - base).days < -120:       # 12월 공고에 1월 마감이 적힌 경우
            d = date(base.year + 1, mo, dd)
        elif (d - base).days > 240:      # 1월에 올라온 글에 지난 12월 마감이 적힌 경우
            d = date(base.year - 1, mo, dd)
        return d.isoformat()
    except ValueError:
        return ""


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
    # 본문에는 '행정 일반', '( 행정 )' 처럼 칸이 벌어진 글자가 많아 붙여 놓고 찾는다
    tight = re.sub(r"\s+", "", text)
    for w in stops:
        text = text.replace(w, "")
        tight = tight.replace(re.sub(r"\s+", "", w), "")
    for w in words:
        if w.lower() in ("it", "ict"):
            if re.search(rf"(?<![A-Za-z]){w}(?![A-Za-z])", text, re.I):
                return True
        elif re.sub(r"\s+", "", w) in tight:
            return True
    return False


# 이 말부터는 모집분야가 아니라 접수 안내다 (우대 자격증·서류 이름에 직무 낱말이 섞인다)
_AFTER = re.compile(r"제출\s*서류|전형\s*(?:방법|절차|일정)|접수\s*방법|근무\s*조건")


def _article(html_text: str) -> tuple[str, bool]:
    """상세 페이지에서 (모집분야가 적힌 앞부분, 본문이 그림뿐인지).

    본문은 화면에 안 보이는 <textarea id="tmp_content"> 안에 HTML 글자로 들어 있다.
    페이지 글자를 통째로 읽으면 태그만 읽다 끝나거나, 아래쪽의 다른 학교 공고 목록까지
    읽게 되므로 반드시 이 칸만 꺼내 한 번 더 풀어서 읽는다.
    """
    soup = BeautifulSoup(html_text, "lxml")
    box = soup.select_one("#tmp_content")
    if box is None:
        raise ValueError("본문 칸을 찾지 못함")
    inner = BeautifulSoup(box.get_text(), "lxml")
    text = squeeze(inner.get_text(" ", strip=True).replace("\xa0", " "))
    image_only = len(text) < 100 and bool(
        inner.select("img") or re.search(r"\.(?:png|jpe?g|gif)", _files(soup), re.I))
    m = _AFTER.search(text, 1500)
    return text[:m.start() if m else 6000], image_only


def _files(soup) -> str:
    return " ".join(x.get_text(" ", strip=True) for x in soup.select("#div_download"))


def _body_text(session, no: str, title: str, log, delay) -> tuple[str, bool] | None:
    """(본문 앞부분, 그림뿐인지). 읽지 못하면 None."""
    try:
        r = request(session, "GET", LIST_URL, log, f"대학교직원신문 상세 {no}",
                    delay=delay, params={"id": BOARD_ID, "no": no},
                    headers=HEADERS, timeout=40, tries=2)
        r.encoding = "euc-kr"
        return _article(r.text)
    except Exception as e:  # noqa: BLE001
        log(f"  상세 {no} 못 읽음: {type(e).__name__} {e}"[:160])
        return None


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


def _cached(cache: dict, no: str) -> dict:
    """캐시 값을 {분야: bool} 로 읽는다. 옛 형식(bool)은 정보통신 결과로 본다."""
    v = cache.get(no)
    if isinstance(v, dict):
        return v
    if isinstance(v, bool):
        return {"정보통신": v}
    return {}


def fetch(cfg: dict, log) -> list[Posting]:
    max_pages = int(cfg.get("max_pages", 6))
    delay = float(cfg.get("delay", 1.2))
    page_param = cfg.get("page_param", "page")
    check_detail = bool(cfg.get("check_detail", True))
    detail_days = int(cfg.get("detail_days", 45))
    max_detail = int(cfg.get("max_detail", 40))
    groups = _groups(cfg)
    today = date.today()

    session = requests.Session()
    seen: set[str] = set()
    first_of_prev_page = None
    out: list[Posting] = []

    for page in range(1, max_pages + 1):
        params = {"id": BOARD_ID}
        if page > 1:
            params[page_param] = page

        try:
            r = request(session, "GET", LIST_URL, log, f"대학교직원신문 {page}p",
                        delay=delay, params=params, headers=HEADERS, timeout=40)
            r.encoding = "euc-kr"
            soup = BeautifulSoup(r.text, "lxml")
        except Exception as e:  # noqa: BLE001
            log(f"대학교직원신문 {page}p 조회 실패: {e}")
            break

        links = [a for a in soup.select("a[href]")
                 if BOARD_ID in a.get("href", "") and _NO.search(a.get("href", ""))]
        if not links:
            break

        head = _NO.search(links[0].get("href", "")).group(1)
        if page > 1 and head == first_of_prev_page:
            log(f"대학교직원신문: {page}p 가 앞 페이지와 같아 중단 (페이지 파라미터 확인 필요)")
            break
        first_of_prev_page = head

        added = 0
        for a in links:
            no = _NO.search(a.get("href", "")).group(1)
            if no in seen:
                continue
            seen.add(no)

            title = squeeze(a.get_text())
            if not title or title.startswith("삭제된 게시물"):
                continue

            tr = a.find_parent("tr")
            tds = tr.select("td") if tr else []
            if len(tds) < 5:
                continue

            num = squeeze(tds[0].get_text())
            if num == "공지" and cfg.get("skip_notice", False):
                continue

            posted = _posted(tds[4].get_text(), today)
            out.append(
                Posting(
                    source="uman",
                    source_label=LABEL,
                    org=squeeze(tds[2].get_text()),
                    title=title,
                    url=f"{LIST_URL}?id={BOARD_ID}&no={no}",
                    start_date=posted,
                    end_date=_deadline(title, today, posted),
                )
            )
            added += 1

        if added == 0:
            break

    if not out:
        raise RuntimeError("목록에서 공고를 하나도 읽지 못함")

    if not check_detail:
        log(f"대학교직원신문: {len(out)}건 수집 (본문 확인 안 함)")
        return out

    # 제목에 직무 관련 말이 이미 있으면 그 분야는 본문을 열 필요가 없다
    cache = _load_cache()
    cutoff = (today - timedelta(days=detail_days)).isoformat()
    looked = 0
    counts = {g["label"]: 0 for g in groups}

    for p in out:
        labels = [g["label"] for g in groups if _has_any(p.title, g["title_words"], [])]
        todo = [g for g in groups if g["label"] not in labels]

        # 이미 마감된 글은 어차피 빠지므로 본문을 열지 않는다
        over = bool(p.end_date and p.end_date < today.isoformat())
        if todo and not over and not (p.start_date and p.start_date < cutoff):
            no = p.url.rsplit("no=", 1)[-1]
            known = _cached(cache, no)
            if any(g["label"] not in known for g in todo) and looked < max_detail:
                got = _body_text(session, no, p.title, log, delay)
                looked += 1
                if got is not None:           # 읽지 못한 글은 기록하지 않고 다음에 다시 본다
                    text, image_only = got
                    # 본문이 그림뿐이면 직무를 알 수 없다. 놓치지 않게 모든 분야로 보여 준다
                    known = {g["label"]: image_only or _has_any(text, g["words"], g["stops"])
                             for g in groups}
                    known["그림"] = image_only
                    cache[no] = known
            labels += [g["label"] for g in todo if known.get(g["label"])]
            if known.get("그림"):
                p.hire_type = "본문이 그림 — 직무 확인 필요"

        p.ncs = ", ".join(labels)
        for lb in labels:
            counts[lb] += 1

    _save_cache(cache)
    detail = " · ".join(f"{k} {v}건" for k, v in counts.items())
    log(f"대학교직원신문: {len(out)}건 중 분야 일치 ({detail}) (본문 확인 {looked}건)")
    # 마감된 글도 돌려준다 (저장된 공고의 마감일을 바로잡는 데 쓰고, 화면에는 안 나온다)
    return [p for p in out if p.ncs or (p.end_date and p.end_date < today.isoformat())]
