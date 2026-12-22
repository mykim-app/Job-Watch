"""패키지를 업데이트한 뒤 프로그램이 정상인지 빠르게 확인한다 (인터넷·메일은 쓰지 않는다).

문제가 있으면 오류로 끝나고, run.sh 가 이전 버전으로 되돌린다.
"""

import importlib

import requests
import yaml
from bs4 import BeautifulSoup

import main
import workday

for _, module, _ in main.COLLECTORS:
    importlib.import_module(f"collectors.{module}")
importlib.import_module("collectors.html_board")

assert yaml.safe_load(open("config.yaml", encoding="utf-8"))["filters"]["include"]
page = BeautifulSoup("<table><tbody><tr><td><a href='x'>공고</a></td></tr></tbody></table>", "lxml")
assert page.select_one("table tbody tr td a").get_text() == "공고"
assert requests.Request("GET", "https://example.org/", params={"q": "전산"}).prepare().url.endswith(
    "q=%EC%A0%84%EC%82%B0")
assert "2026-12-25" in (workday._from_package(2026, print) or ())
