#!/bin/bash
# NAS 작업 스케줄러가 도커 컨테이너 안에서 실행하는 스크립트.
# 로그는 /app/logs 아래에 주 단위 파일로 쌓이고, 1년이 지난 파일은 스스로 지운다.

cd /app || exit 1
export HOME=/app
export TZ="${TZ:-Asia/Seoul}"

LOG_DIR=/app/logs
# 로그와 공고 데이터를 같은 기간만큼 보관한다 (.env 의 KEEP_DAYS 로 조절)
KEEP_DAYS="${KEEP_DAYS:-365}"
mkdir -p "$LOG_DIR"

# ISO 기준 주 (월요일 시작). 예: 2026-W36
LOG="$LOG_DIR/$(date +%G-W%V).log"

# 이 아래 모든 출력은 이번 주 로그 파일로 들어간다
exec >> "$LOG" 2>&1

echo ""
echo "═════════ $(date '+%Y-%m-%d %H:%M:%S') 시작 ═════════"

# 수동 실행과 예약 실행이 겹치면 메일이 두 번 갈 수 있어 하나만 돌게 한다
mkdir -p .cache
exec 9> .cache/run.lock
if ! flock -n 9; then
  echo "다른 실행이 진행 중이라 이번에는 건너뜁니다"
  exit 0
fi

# 실행할 때마다 설정 줄이 늘어나지 않게 한 번만 넣는다
git config --global --get-all safe.directory | grep -qx /app || git config --global --add safe.directory /app

DATA=docs/data/postings.json

# GitHub 의 최신 코드로 맞춘다. 'git pull --rebase' 는 양쪽에서 같은 파일이 바뀌면
# 충돌 상태로 멈춰 그 뒤 모든 실행이 막히므로 쓰지 않는다.
# 아직 못 올린 공고 데이터가 있으면 그것만 지켜서 다시 얹는다.
sync_code() {
  git fetch -q origin main || { echo "GitHub 에서 최신 코드를 못 받음 (기존 코드로 계속)"; return 1; }
  local keep=""
  if [ -n "$(git status --porcelain -- $DATA)" ] || ! git diff --quiet "$(git merge-base HEAD origin/main)" HEAD -- $DATA; then
    if python -c "import json,sys; json.load(open(sys.argv[1], encoding='utf-8'))" $DATA 2>/dev/null; then
      keep=.cache/postings.keep
      cp $DATA $keep
    fi
  fi
  git rebase --abort 2>/dev/null
  git checkout -q -f -B main origin/main || { echo "코드 맞추기 실패"; return 1; }
  if [ -n "$keep" ]; then
    cp $keep $DATA
    echo "지난번에 못 올린 공고 데이터를 이어서 사용합니다"
  fi
}
sync_code

# 실행할 때마다 모든 패키지(딸려 오는 것과 pip 포함)를 최신으로 맞춘다.
#  - 업데이트를 못 해도(인터넷 문제 등) 설치돼 있는 버전으로 계속한다
#  - 업데이트 뒤 selfcheck.py 가 실패하면 이전 버전으로 되돌린다
#  - 미리 만들어진 파일(wheel)만 받는다. 설치 중에 남의 스크립트가 실행되지 않는다
update_packages() {
  local pip=".venv/bin/python -m pip --disable-pip-version-check"
  local opt="-q --only-binary :all: --timeout 20 --retries 1 --root-user-action=ignore"
  local before=.cache/pkg_before.txt after=.cache/pkg_after.txt out=.cache/pip.txt fail=""

  if ! .venv/bin/python -c "" 2>/dev/null; then
    echo "가상환경을 처음 만드는 중 (1~2분)"
    rm -rf .venv
    python -m venv .venv
  fi
  $pip freeze --all 2>/dev/null | sort > $before

  if ! timeout 600 $pip install $opt --upgrade --upgrade-strategy eager pip -r requirements.txt > $out 2>&1 \
     || grep -q "Retrying" $out; then      # pip 은 접속이 안 돼도 성공으로 끝날 때가 있다
    fail=1
    echo "패키지 업데이트를 확인하지 못함 (설치된 버전으로 계속): $(tail -1 $out | cut -c1-160)"
  fi
  $pip freeze --all 2>/dev/null | sort > $after

  if cmp -s $before $after; then
    [ -n "$fail" ] || echo "패키지: 모두 최신"
    return
  fi
  echo "패키지 업데이트: $(comm -13 $before $after | tr '\n' ' ')"
  if ! .venv/bin/python selfcheck.py; then
    echo "⚠ 업데이트한 패키지에 문제가 있어 이전 버전으로 되돌립니다"
    if timeout 600 $pip install $opt -r $before && .venv/bin/python selfcheck.py; then
      echo "이전 버전으로 되돌림 완료"
    else
      echo "⚠ 되돌리지 못함 — 로그를 확인하세요"
    fi
  fi
}
update_packages

.venv/bin/python main.py
RC=$?
.venv/bin/python keepalive.py || true

git add docs/data/postings.json
if git diff --staged --quiet; then
  echo "저장할 변경 없음"
else
  git -c user.name=job-watch -c user.email=job-watch@nas \
      commit -q -m "공고 갱신 $(date '+%Y-%m-%d %H:%M')"
  # 도는 몇 분 사이 GitHub 에서 파일을 고쳤으면 거절되므로, 최신으로 맞춘 뒤 한 번 더 올린다
  if git push -q origin HEAD:main 2>/dev/null; then
    echo "GitHub 반영 완료"
  elif sync_code && git add $DATA && git -c user.name=job-watch -c user.email=job-watch@nas \
         commit -q -m "공고 갱신 $(date '+%Y-%m-%d %H:%M')" && git push -q origin HEAD:main; then
    echo "GitHub 반영 완료 (실행 중 바뀐 코드와 합침)"
  else
    echo "GitHub 반영 실패 (다음 실행 때 다시 시도)"
  fi
fi

# 1년 지난 주간 로그 정리
DELETED=$(find "$LOG_DIR" -maxdepth 1 -name '*.log' -type f -mtime +"$KEEP_DAYS" -print -delete 2>/dev/null | wc -l)
if [ "$DELETED" -gt 0 ]; then
  echo "오래된 로그 ${DELETED}개 삭제 (보관 ${KEEP_DAYS}일)"
fi

echo "───────── $(date '+%H:%M:%S') 끝 (종료코드 $RC)"
exit $RC
