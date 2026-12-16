"""
출근길 법령 튜터 — 일일 학습 카드 생성 (M2.6 재설계 R3)
=====================================================
하루 1건. --days 옵션으로 여러 날치 한 번에 생성 (테스트용).

자료 균형: 해설집 + 행정심판례 + 대법원·하급심 판례를 모두 LLM 컨텍스트에 제공.
프롬프트 보수화: 원본에 없는 수치·해석 추가 금지 (할루시네이션 최소화),
                법률 용어는 결정문·판결문 표현 그대로.

입력 (tutor/data/, build_indexes.py 산출물):
  index_articles.json, index_law_comment.json,
  index_cases.json, cases_excerpts.json,
  index_court_cases.json, court_cases_data.json
  + ../alarm/data/recent_revisions.json

출력: tutor/data/daily_YYYY-MM-DD.json — 1건 카드

환경변수:
  GEMINI_API_KEY (필수), GEMINI_MODEL (기본 gemini-3.8-flash)

사용법:
  py tutor/build_tutor_content.py --date 2026-05-14            # 1일치
  py tutor/build_tutor_content.py --date 2026-05-14 --days 5   # 5일치
  py tutor/build_tutor_content.py --date 2026-05-14 --dry-run
  py tutor/build_tutor_content.py --date 2026-05-14 --no-llm
"""

import argparse
import hashlib
import json
import math
import os
import re
import subprocess
import sys
import time
from datetime import datetime, date, timedelta
from pathlib import Path

import requests

# Phase 2 2b-γ: 판례 페어링 + LLM 정리 (case 카드용)
from case_pairing import select_paired_case, ARTICLE_CATEGORY_MAP
from case_llm import (
    CRITICAL_KEYS,
    REQUIRED_KEYS,
    count_empty_required_fields,
    generate_case_learning_content,
)

# Phase 3 S5 — 평일 5장 multi-law 슬롯 (메모리 사용자 결정 2026-05-20: 도교법 3 + 교특법 1 + 회전 1)
# WEEKDAY_SLOTS[weekday] = (card_type, group). group=None은 ROTATION_GROUPS에서 주차 cursor로 결정.
# 2026-10-10 주간 편성 v2 (사용자 확정 — Codex 품질감사 편성안):
#   월 = 도교법 핵심 법률 조문(주제 리더) / 화 = 전날 주제의 시행령·시행규칙 묶음(sub_laws)
#   수 = 새 도교법 법률 조문 / 목 = 교특법·특가법 격주(사고 판례 결합) / 금 = 도교법 판례
# 보조법령 4그룹(자관법·여객·화물·형소법)은 매일 카드 회전에서 제외 (추후 참고자료로 분리).
# 기존 금요일 회전(ROTATION_GROUPS)·v1 편성은 과거 schedule 호환을 위해 코드만 유지.
WEEKDAY_SLOTS = {
    0: ('article',  'road'),    # 월 — 도교법 법률 (주제 리더)
    1: ('sub_laws', 'road'),    # 화 — 월요일 주제의 시행령·시행규칙 묶음
    2: ('article',  'road'),    # 수 — 도교법 법률 (새 주제)
    3: ('article',  None),      # 목 — 교특법/특가법 격주 (_resolve_thursday_slot)
    4: ('case',     'road'),    # 금 — 도교법 판례 (+ 기존 학습원칙 카드 병행)
}

# 목요일 격주 — EPOCH 기준 주차 홀수 = 교특법(tlspc), 짝수 = 특가법(tkga).
# 둘 다 사고 판례 결합 카드(find_other_group_cases 회전). 2026-10-15(주차 41, 홀수)=교특법 시작.
TLSPC_BIWEEKLY_PARITY = 1


def _resolve_thursday_slot(target_date):
    week_index = (target_date - EPOCH).days // 7
    if week_index % 2 == TLSPC_BIWEEKLY_PARITY:
        return ('article', 'tlspc')
    return ('article', 'tkga')

# Phase 3 S8 — 금요일 회전 그룹 5개 (주차 cursor % ROTATION_PERIOD 로 순환)
ROTATION_GROUPS = ('tkga', 'car_mgmt', 'passenger_transport', 'cargo_transport', 'crim_proc')
# ROTATION_PERIOD: 회전 주기. ROTATION_GROUPS 길이와 분리해서 명시 상수로 고정 —
# 미래에 그룹을 6개로 늘려도 기존 schedule의 cursor 안정성 유지 (Codex PR-B 권장).
# ROTATION_GROUPS 길이가 ROTATION_PERIOD 초과 시 초과분은 회전에 포함 안 됨(추후 의도 결정).
ROTATION_PERIOD = 5
assert len(ROTATION_GROUPS) <= ROTATION_PERIOD, (
    f"ROTATION_GROUPS({len(ROTATION_GROUPS)}) > ROTATION_PERIOD({ROTATION_PERIOD}) — "
    "회전에서 일부 그룹 누락. ROTATION_PERIOD를 늘리거나 그룹 분리 정책 확정 필요."
)

# 옛 호환 (string schedule 형식 처리용. 새 코드는 WEEKDAY_SLOTS 우선)
WEEKDAY_CASE = (1,)              # 도교법 case (옛 모델은 1·3, 새 모델은 1만)
WEEKDAY_ARTICLE = (0, 2, 4)      # 옛 호환 (월·수·금 도교법 article)

SCRIPT_DIR = Path(__file__).parent
OUTPUT_DIR = SCRIPT_DIR / 'data'

# Phase 6: 학습 원칙 카드 (금요일 노출)
PRINCIPLES_PATH = OUTPUT_DIR / 'principles.json'
VALIDATE_SCRIPT = SCRIPT_DIR / 'validate_principles.py'
# 원칙 순환 기준일 — (target_date - EPOCH).days // 7 로 주차 누적 인덱스 계산.
# ISO 주차 % N 방식은 연도 경계에서 중복/역행 가능 (Codex 권장).
PRINCIPLE_EPOCH = date(2026, 1, 5)  # 2026년 첫 월요일 (주차 인덱스 기준)


def _load_principles():
    """principles.json 로드. 실패 시 빈 리스트 — 호출자가 빈 처리."""
    if not PRINCIPLES_PATH.exists():
        return []
    try:
        data = json.loads(PRINCIPLES_PATH.read_text(encoding='utf-8'))
        return data.get('principles', []) or []
    except (json.JSONDecodeError, OSError):
        return []


def _pick_principle_for_friday(target_date):
    """금요일에 노출할 학습 원칙 카드 선택.

    EPOCH(2026-01-05) 기준 (target_date - EPOCH).days // 7 로 주차 누적 인덱스
    계산. 연도 경계 무관, 같은 날짜 빌드 반복해도 결과 동일 (상태 저장 없음).
    """
    principles = _load_principles()
    if not principles:
        return None
    week_idx = (target_date.date() - PRINCIPLE_EPOCH).days // 7
    idx = week_idx % len(principles)
    return principles[idx]

INDEX_LAW = OUTPUT_DIR / 'index_law_comment.json'
INDEX_CASES = OUTPUT_DIR / 'index_cases.json'
CASES_EXCERPTS = OUTPUT_DIR / 'cases_excerpts.json'
INDEX_COURT = OUTPUT_DIR / 'index_court_cases.json'
COURT_DATA = OUTPUT_DIR / 'court_cases_data.json'
INDEX_ARTICLES = OUTPUT_DIR / 'index_articles.json'
INDEX_TOPIC = OUTPUT_DIR / 'index_topic_docs.json'
INDEX_LAW_ARTICLES = OUTPUT_DIR / 'index_law_articles.json'  # 현행 조문 본문
INDEX_LAW_HISTORY = OUTPUT_DIR / 'index_law_history.json'    # 조문별 실질 개정 시행일 (R9-3)
MEANINGFUL_DIFFS = OUTPUT_DIR / 'meaningful_diffs.json'      # F2 적용된 의미 변경 자료 (S7)
SCHEDULE_PATH = OUTPUT_DIR / 'schedule.json'                 # 날짜→조문 고정 (R8 E)
INPUT_REVISIONS = SCRIPT_DIR.parent / 'alarm' / 'data' / 'recent_revisions.json'

WEIGHT_POOL_SIZE = 200       # 가중치 상위 K개 풀 (Phase 1: 풀 전체 활용 위해 충분히 크게)
MAX_ADMIN_CASES = 2          # 카드에 최종 노출할 행정심판례 수 (관련성 필터 후)
MAX_COURT_CASES = 2          # 카드에 최종 노출할 대법원 판례 수 (관련성 필터 후)
CAND_ADMIN = 5               # 관련성 필터에 넘길 행정심판례 후보 수 (R10-4)
CAND_COURT = 6               # 관련성 필터에 넘길 대법원 판례 후보 수 (R10-4)
MAX_TOPIC_CHUNKS = 2         # LLM 컨텍스트에 넣을 주제 실무자료 청크 수
CASE_CONTEXT_CHARS = 1400    # 판례 1건당 LLM에 넣을 본문 길이
MAX_HISTORY_CHANGES = 5      # S7: 카드에 넣을 조문 연혁 변화 수 (최신순)
HISTORY_KEYWORD_LIMIT = 4    # S7: 변화당 추가/삭제 키워드 수
EPOCH = datetime(2026, 1, 1)

# case 카드 빈 필드 폴백 — 6필드 중 3개 이상 비거나 CRITICAL_KEYS(oneliner·fact_summary·conclusion)
# 중 하나라도 비면 1회 재페어링 후 그래도 못 쓰면 article 카드로 폴백
EMPTY_FIELD_FALLBACK_THRESHOLD = 3

GEMINI_API_KEY = os.getenv('GEMINI_API_KEY', '').strip()
GEMINI_MODEL = os.getenv('GEMINI_MODEL', 'gemini-3.8-flash').strip()
# 2026-10-18: 3.8-flash가 새벽 시간대 429(한도)·503(혼잡)으로 전 재시도 실패하는 사례
# (10/16 판례 카드) — 주 모델 소진 시 검증된 구 모델로 1회 폴백
GEMINI_FALLBACK_MODEL = os.getenv('GEMINI_FALLBACK_MODEL', 'gemini-2.5-flash').strip()
GEMINI_URL = ('https://generativelanguage.googleapis.com/v1beta/'
              'models/{model}:generateContent?key={key}')
GEMINI_TIMEOUT = 60
# 2026-12-16: 실행 전체 시간 예산(--time-budget). GitHub job timeout(강제 취소 → 커밋·Issue 단계까지
# 증발)에 걸리기 전에 스스로 멈추기 위한 마감 시각(monotonic). None이면 무제한.
_DEADLINE = None


def _remaining_budget():
    if _DEADLINE is None:
        return None
    return _DEADLINE - time.monotonic()


def _wait_within_budget(wait, reason, attempt, max_retries):
    """재시도 대기 — 남은 예산이 대기+최소 호출 시간보다 적으면 False(재시도 포기)."""
    remaining = _remaining_budget()
    if remaining is not None and wait + 10 > remaining:
        print(f"    ⏱️ 시간 예산 부족({remaining:.0f}초) — {reason} 재시도 포기")
        return False
    print(f"    ⏳ {reason} — {wait}초 후 재시도 ({attempt+1}/{max_retries+1})")
    time.sleep(wait)
    return True


def _looks_like_json(text):
    try:
        json.loads(_strip_codeblock(text))
        return True
    except (ValueError, TypeError):
        return False

TEACHING_KEYWORDS = ('교육', '강의', '수강생', '학습', '교통안전', '훈련', '교습', '안전교육', '교육생')

# R7-6: 자료 근거 없이 쓰면 안 되는 위험한 일반화 표현 (판례 결론은 사실관계에 한정)
HARD_GENERALIZATIONS = ('무관하게', '예외 없이', '예외없이', '모든 경우에', '어떤 경우에도')

# PR-H5-δ: 사후 검증 — 다른 조문(주로 도교법 내부) 처벌 사유 키워드.
# 카드 LLM 출력에 등장하지만 조문 원문(article_text)에 없으면 "외부 누출" — 할루시네이션 의심.
# 주제별로 묶어 한 주제의 어느 변형이든 매칭. (사용자 보고 2026-05-27: 제150조 카드에 음주측정거부 등장)
SUSPECT_KEYWORDS_BY_THEME = {
    '음주측정거부': ('음주측정거부', '음주측정 거부', '음주측정에 응하지', '측정 요구에 불응', '측정요구에 불응'),
    '음주운전': ('음주운전', '주취운전', '혈중알코올농도'),
    '무면허운전': ('무면허운전', '무면허 운전'),
    '뺑소니_도주': ('뺑소니', '도주차량', '도주치사', '도주치상'),
    '사고미조치': ('사고미조치', '사고후미조치', '사고 후 미조치'),
    '위험운전치사상': ('위험운전치사', '위험운전치상', '위험운전치사상'),
}


def detect_external_keywords(generated, article_text, extra_allowed_texts=()):
    """카드 LLM 출력의 의심 키워드가 허용 근거 텍스트에 없으면 '외부 누출' 감지.

    extra_allowed_texts: 조문 본문 외 추가 허용 근거 (예: 카드에 제공된 판례 원문).
    판례 사실관계에는 조문에 없는 '음주운전' 등이 합법적으로 등장하므로,
    제공된 판례 원문에 있는 표현은 누출로 보지 않는다 (2026-10-10 Codex 설계검증).

    Returns: 누출 주제 리스트 (예: ['음주측정거부']). 누출 없으면 [].
    """
    if not generated or not article_text:
        return []
    allowed_texts = [article_text] + [t for t in extra_allowed_texts if t]
    # 카드 출력 텍스트 모두 모음 (article 카드 6필드 + case 카드 6필드 모두 커버)
    out = []
    for k in ('oneliner', 'explanation', 'case_analysis', 'teaching_application',
              'fact_summary', 'legal_issue', 'conclusion', 'reference_digest'):
        v = generated.get(k)
        if isinstance(v, str):
            out.append(v)
    for lf in ('key_issues', 'study_points'):
        items = generated.get(lf) or []
        for it in items:
            if isinstance(it, str):
                out.append(it)
    for rc in generated.get('related_cases') or []:
        if isinstance(rc, dict):
            for v in rc.values():
                if isinstance(v, str):
                    out.append(v)
    output_text = ' '.join(out)

    leaked = []
    for theme, variants in SUSPECT_KEYWORDS_BY_THEME.items():
        out_hit = any(v in output_text for v in variants)
        if not out_hit:
            continue
        # 출력에 있는데 허용 근거(조문 본문·제공 판례 원문) 어디에도 없으면 누출
        allowed_hit = any(v in t for t in allowed_texts for v in variants)
        if not allowed_hit:
            leaked.append(theme)
    return leaked


# R8 C3: 판례 제목에 남길 도로교통·교통 관련 죄명 키워드
TRAFFIC_TITLE_KEYWORDS = ('도로교통법', '교통사고', '교통', '운전', '도주치', '자동차', '음주', '무면허')


def clean_case_title(name):
    """경합범 판례 사건명에서 도로교통·교통 관련 죄명만 남김 (다른 죄명 제거).
    전부 제거되면 원본 유지 — 빈 제목 방지 (원본 case_name은 인덱스에 보존)."""
    if not name or '·' not in name:
        return name
    parts = [p.strip() for p in name.split('·') if p.strip()]
    kept = [p for p in parts if any(k in p for k in TRAFFIC_TITLE_KEYWORDS)]
    return '·'.join(kept) if kept else name


def parse_date_tuple(s):
    """날짜 문자열 → (년, 월, 일) 튜플. '2023.06.29'·'20230101'·'2023-1-9' 등. 실패 시 None."""
    if not s:
        return None
    raw = str(s).strip()
    if re.fullmatch(r'\d{8}', raw):
        return (int(raw[:4]), int(raw[4:6]), int(raw[6:8]))
    m = re.search(r'(\d{4})\D{1,3}(\d{1,2})\D{1,3}(\d{1,2})', raw)
    if m:
        return (int(m.group(1)), int(m.group(2)), int(m.group(3)))
    return None


# ─── 인덱스 로더 ──────────────────────────────────────────────

def load_indexes():
    def _load(path, root, default):
        if path.exists():
            return json.loads(path.read_text(encoding='utf-8')).get(root, default)
        print(f"  ⚠️ {path.name} 없음")
        return default
    # S7: 의미 변경 자료 로드 — meaningful_diffs.json의 '법률' 섹션. 없으면 {} fallback.
    meaningful_diffs = {}
    if MEANINGFUL_DIFFS.exists():
        try:
            md = json.loads(MEANINGFUL_DIFFS.read_text(encoding='utf-8'))
            meaningful_diffs = md.get('법률', {}) or {}
        except (json.JSONDecodeError, OSError):
            print("  ⚠️ meaningful_diffs.json 손상 — 연혁 변화 컨텍스트 미사용")
    else:
        print("  ℹ️ meaningful_diffs.json 없음 — 연혁 변화 컨텍스트 미사용")

    idx = {
        'law': _load(INDEX_LAW, '조문별', {}),
        'cases': _load(INDEX_CASES, '조문별', {}),
        'excerpts': _load(CASES_EXCERPTS, '데이터', {}),
        'court_index': _load(INDEX_COURT, '조문별', {}),
        'court_data': _load(COURT_DATA, '데이터', {}),
        'articles': _load(INDEX_ARTICLES, '조문별', {}),
        'topic_docs': _load(INDEX_TOPIC, '청크', []),
        'law_articles': _load(INDEX_LAW_ARTICLES, '조문별', {}),
        'law_history': _load(INDEX_LAW_HISTORY, '조문별', {}),
        'meaningful_diffs': meaningful_diffs,   # S7
        'revisions': None,
    }
    if INPUT_REVISIONS.exists():
        idx['revisions'] = json.loads(INPUT_REVISIONS.read_text(encoding='utf-8'))
    return idx


def load_schedule():
    """날짜→조문 고정표. 없으면 빈 dict (R8 E — 인덱스가 바뀌어도 기존 배정 유지)."""
    if SCHEDULE_PATH.exists():
        try:
            return json.loads(SCHEDULE_PATH.read_text(encoding='utf-8'))
        except (json.JSONDecodeError, OSError):
            print("  ⚠️ schedule.json 손상 — 새로 시작")
    return {}


def save_schedule(schedule):
    SCHEDULE_PATH.write_text(
        json.dumps(schedule, ensure_ascii=False, indent=2, sort_keys=True), encoding='utf-8')


# ─── 선정 (하루 1건) ──────────────────────────────────────────────

def _road_excluded_articles():
    """교수 강의 무관 조문 제외 목록 (study_whitelist road.exclude_articles).
    2026-10-10 교차검증: 학원(제99~119조)·삭제조문(120~130)·행정조직(141~147의3)이
    가중치 풀에 올라와 출제됨 (운영 99일 중 학원 조문 5회) — 관련성 강제 필터."""
    cache = globals().setdefault('_road_excl_cache', {})
    if 'set' not in cache:
        wl = _load_study_whitelist()
        cache['set'] = {str(x) for x in ((wl.get('road') or {}).get('exclude_articles') or [])}
    return cache['set']


def _select_article_stride(articles, target_date, schedule, pool_size=WEIGHT_POOL_SIZE):
    """가중치 상위 풀에서 보폭 순회로 결정론적 article 선정 (Phase 1 기존 로직).
    2026-10-10: 교수 관련성 제외 목록(_road_excluded_articles) 필터 적용."""
    excl = _road_excluded_articles()
    pool = sorted(((k, v) for k, v in articles.items() if k not in excl),
                  key=lambda kv: -kv[1].get('weight_score', 0))[:pool_size]
    if not pool:   # 필터 후 빈 풀 가드 — 제외 목록 과확장 시 원본 풀로 폴백 (Codex 권장)
        pool = sorted(articles.items(), key=lambda kv: -kv[1].get('weight_score', 0))[:pool_size]
    n = len(pool)
    days = (target_date - EPOCH).days
    stride = 7
    while stride > 1 and math.gcd(stride, n) != 1:
        stride -= 1
    return pool[(days * stride) % n][0]


def _extract_prev_jo(target_date, articles, schedule, pool_size):
    """전날 article의 jo. 전날 schedule에 없으면 deterministic resolve (단 schedule엔 저장 안 함)."""
    prev_date = target_date - timedelta(days=1)
    prev_key = prev_date.strftime('%Y-%m-%d')
    existing = schedule.get(prev_key)
    if isinstance(existing, str) and existing in articles:
        return existing
    if isinstance(existing, dict):
        jo = existing.get('article')
        if jo and jo in articles:
            return jo
    # 전날 미배정 — stride 알고리즘으로 deterministic resolve
    jo = _select_article_stride(articles, prev_date, schedule, pool_size)
    if jo in articles:
        return jo
    return None


def _extract_recent_case_history(schedule, target_date, lookback_days=14):
    """recent_history: 최근 N일 case 카드의 (source, case_no) 튜플 set.
    case_pairing.select_paired_case가 중복 회피용으로 사용."""
    history = []
    for d in range(1, lookback_days + 1):
        prev = (target_date - timedelta(days=d)).strftime('%Y-%m-%d')
        entry = schedule.get(prev)
        if isinstance(entry, dict) and entry.get('type') == 'case':
            source = entry.get('source')
            case_no = entry.get('case_no')
            if source and case_no:
                history.append((source, case_no))
    return history


def is_llm_ok(status):
    """viewer의 isLlmOk와 같은 정책 — 'ok'와 재페어링 성공('ok_re_paired') 모두 통과."""
    return status in ('ok', 'ok_re_paired')


def is_usable_case_learning_content(lc):
    """case 카드 learning_content가 viewer 노출에 사용 가능한지.
    False면 호출부가 재페어링 또는 article 폴백을 수행."""
    if not isinstance(lc, dict):
        return False
    if '_error' in lc:           # case_llm의 json_parse_failed 마커
        return False
    for k in CRITICAL_KEYS:      # 핵심 3필드 중 하나라도 비면 못 씀
        v = lc.get(k)
        if not isinstance(v, str) or not v.strip():
            return False
    return count_empty_required_fields(lc) < EMPTY_FIELD_FALLBACK_THRESHOLD


def _try_case_selection(target_date, articles, schedule, indexes, pool_size,
                         exclude_case_keys=None):
    """화·목 — 전날 조문에 페어링된 case 선정. 실패 시 None (호출부에서 article fallback).

    exclude_case_keys: 이번 빌드에서 이미 실패해 제외할 (source, case_no) 튜플 목록.
                      14일 recent_history(장기 중복 방지)와 합쳐 select_paired_case에 전달.
    """
    prev_jo = _extract_prev_jo(target_date, articles, schedule, pool_size)
    # 2026-10-10 교차검증 확정 버그: 판례 페어링이 '전날 조문' 1개에 묶이는데
    # ARTICLE_CATEGORY_MAP은 19개 조문만 커버 + 매핑돼도 조문별 판례 풀이 빌 수 있음
    # → 20주 연속 판례 카드 0장. 전날 조문(매핑 시)을 1순위로 하되, 날짜 기반
    # 회전 시작점부터 판례 가능 조문 전체를 성공할 때까지 순회한다
    # ('하루 주제 통일'보다 판례 카드 존속 우선).
    capable = [j for j in sorted(ARTICLE_CATEGORY_MAP, key=_jokey_order)
               if j in articles]
    jo_candidates = []
    if prev_jo and str(prev_jo) in ARTICLE_CATEGORY_MAP:
        jo_candidates.append(prev_jo)
    if capable:
        start = (target_date - EPOCH).days % len(capable)
        jo_candidates += [j for j in capable[start:] + capable[:start]
                          if j not in jo_candidates]
    if not jo_candidates:
        return None

    excerpts = indexes['excerpts']
    court_data = indexes['court_data']
    recent_history = _extract_recent_case_history(schedule, target_date)
    exclude = list(exclude_case_keys or [])

    case_result = None
    for jo_try in jo_candidates:
        admin_cases = []
        for cn in (indexes['cases'].get(jo_try, []) or []):
            ex = excerpts.get(cn)
            if not ex:
                continue
            admin_cases.append({**ex, 'case_no': cn})
        court_cases_dict = {cid: court_data[cid]
                            for cid in (indexes['court_index'].get(jo_try, []) or [])
                            if cid in court_data}
        case_result = select_paired_case(jo_try, target_date.strftime('%Y-%m-%d'),
                                         admin_cases, court_cases_dict,
                                         recent_history + exclude)
        if case_result:
            if jo_try != prev_jo:
                print(f"  ℹ️ 판례 조문 독립 선정 — 제{jo_try}조 (전날 제{prev_jo}조는 판례 매핑/풀 없음)")
            prev_jo = jo_try
            break
    if not case_result:
        return None
    jo_entry = articles.get(prev_jo, {})
    jo_title_entry = indexes['law'].get(prev_jo, {})
    jo_title = jo_title_entry.get('title', '') if isinstance(jo_title_entry, dict) else ''
    return {
        'card_type': 'case',
        'group': 'road',
        'jo': prev_jo,
        'jo_title': jo_title,
        'info': jo_entry,
        'case': case_result,
        'basis': {
            'weight_score': jo_entry.get('weight_score', 0) if isinstance(jo_entry, dict) else 0,
            'category': case_result.get('category', '미분류'),
            'paired_article': prev_jo,
            'priority_matched': case_result.get('priority_matched', False),
            'admin_case_count': jo_entry.get('admin_case_count', 0) if isinstance(jo_entry, dict) else 0,
            'court_case_count': jo_entry.get('court_case_count', 0) if isinstance(jo_entry, dict) else 0,
        },
    }


def _make_article_selection(jo, articles):
    info = articles[jo]
    return {
        'card_type': 'article',
        'group': 'road',
        'jo': jo,
        'info': info,
        'basis': {
            'weight_score': info.get('weight_score', 0),
            'category': (info.get('categories') or ['미분류'])[0],
            'admin_case_count': info.get('admin_case_count', 0),
            'court_case_count': info.get('court_case_count', 0),
        },
    }


# Phase 3 S5 — 다른 그룹 article 카드 (도교법 외)
def _load_other_group_article(group, jo):
    """메인 워크트리 data/three_tier_articles_{group}.json에서 법률 조문 본문 로드.
    SCRIPT_DIR = .../도로교통법-한눈에/tutor → parent = .../도로교통법-한눈에 → data/...
    캐시 글로벌(_other_art_cache)로 반복 IO 회피. JSON 손상 시 None 폴백."""
    cache = globals().setdefault('_other_art_cache', {})
    if group not in cache:
        suffix = '' if group == 'road' else f'_{group}'
        art_path = SCRIPT_DIR.parent / 'data' / f'three_tier_articles{suffix}.json'
        if not art_path.exists():
            cache[group] = None
        else:
            try:
                with open(art_path, 'r', encoding='utf-8') as f:
                    cache[group] = json.load(f)
            except (json.JSONDecodeError, OSError) as e:
                print(f"  ⚠️ three_tier_articles{suffix}.json 로드 실패: {e}")
                cache[group] = None
    data = cache[group]
    if not data:
        return None
    return ((data.get('법률') or {}).get('조문') or {}).get(jo)


def _load_other_group_history(group):
    """Phase 3 PR-F — 다른 그룹 article_history_{group}.json 캐시 로드.
    조문 연혁(history_evolution) 추출용. JSON 손상 시 None 폴백."""
    cache = globals().setdefault('_other_history_cache', {})
    if group not in cache:
        suffix = '' if group == 'road' else f'_{group}'
        path = SCRIPT_DIR.parent / 'data' / f'article_history{suffix}.json'
        if not path.exists():
            cache[group] = None
        else:
            try:
                with open(path, 'r', encoding='utf-8') as f:
                    cache[group] = json.load(f)
            except (json.JSONDecodeError, OSError) as e:
                print(f"  ⚠️ article_history{suffix}.json 로드 실패: {e}")
                cache[group] = None
    return cache[group]


def _extract_jo_history(group, jo, max_changes=3):
    """Phase 3 PR-F — 특정 조문(jo)의 변경 이력 N건 추출 (공포일 desc).
    반환: [{공포일자, 시행일자, 제개정구분, 제개정이유}, ...] 또는 []."""
    data = _load_other_group_history(group)
    if not data:
        return []
    law_versions = ((data.get('법령') or {}).get('법률') or {}).get('버전', [])
    matches = []
    for v in law_versions:
        if jo in (v.get('변경조문키') or []):
            reason = (v.get('제개정이유') or '').strip()
            if len(reason) > 220:
                reason = reason[:220].replace('\n', ' ').strip() + '…'
            matches.append({
                '공포일자': v.get('공포일자', ''),
                '시행일자': v.get('시행일자', ''),
                '제개정구분': v.get('제개정구분', ''),
                '제개정이유': reason,
            })
    matches.sort(key=lambda x: x.get('공포일자', ''), reverse=True)
    # 같은 공포일자 중복 제거 (article_history는 같은 공포일에 여러 버전 분리 추적할 수 있음)
    seen, deduped = set(), []
    for m in matches:
        pub = m.get('공포일자', '')
        if pub and pub in seen:
            continue
        seen.add(pub)
        deduped.append(m)
    return deduped[:max_changes]


def _load_study_whitelist():
    """tutor/data/study_whitelist.json 캐시 로드. JSON 손상 시 빈 dict 폴백."""
    cache = globals().setdefault('_wl_cache', {})
    if 'wl' not in cache:
        wl_path = OUTPUT_DIR / 'study_whitelist.json'
        if not wl_path.exists():
            cache['wl'] = {}
        else:
            try:
                with open(wl_path, 'r', encoding='utf-8') as f:
                    cache['wl'] = json.load(f)
            except (json.JSONDecodeError, OSError) as e:
                print(f"  ⚠️ study_whitelist.json 로드 실패: {e}")
                cache['wl'] = {}
    return cache['wl']


def _extract_recent_group_articles(schedule, target_date, group, lookback_days=21):
    """같은 그룹 최근 사용 조문 set. 회전 시 중복 회피용."""
    used = set()
    for d in range(1, lookback_days + 1):
        prev = (target_date - timedelta(days=d)).strftime('%Y-%m-%d')
        entry = schedule.get(prev)
        if isinstance(entry, dict) and entry.get('group') == group and entry.get('article'):
            used.add(entry['article'])
    return used


def _jokey_order(k):
    """조키 '5의3' → (5, 3) 튜플. 'all' 모드 article 정렬용.
    Codex 권장 — `$`로 손상 키 방어. 끝까지 형식 일치하지 않는 키는 정렬 끝에."""
    import re
    m = re.match(r'^(\d+)(?:의(\d+))?$', str(k or ''))
    if not m:
        return (999999, 0)
    return (int(m.group(1)), int(m.group(2)) if m.group(2) else 0)


def _resolve_rotation_group(target_date):
    """Phase 3 S8 — 금요일 회전 슬롯의 그룹 결정. EPOCH 기준 주차 % ROTATION_PERIOD.
    ROTATION_GROUPS의 처음 ROTATION_PERIOD 개만 회전. 초과분은 회전에 포함 안 됨(추후 정책 결정)."""
    delta_days = (target_date - EPOCH).days
    week_index = delta_days // 7
    return ROTATION_GROUPS[week_index % ROTATION_PERIOD]


def _group_occurrence_index(group, target_date):
    """EPOCH 이후 이 그룹이 평일 슬롯에서 몇 번째로 등장하는지(0-based).
    - tlspc (목 격주, 2026-10-10~): 2주마다 1번 → week_index // 2
      (week_index 그대로 쓰면 격주 주차가 전부 홀수라 조문 2개 중 하나만 반복됨)
    - 회전 그룹 (금): ROTATION_PERIOD주마다 1번 → week_index // ROTATION_PERIOD
    - 그 외: week_index 기본"""
    delta_days = (target_date - EPOCH).days
    week_index = delta_days // 7
    if group in ('tlspc', 'tkga'):
        # 목요일 격주 교대 (2026-10-10 편성 v2) — week//2로 occurrence가 1씩 증가해야
        # 화이트리스트 조문이 교대로 나온다 (week 그대로면 같은 홀짝만 와서 한 조문 고정)
        return week_index // 2
    if group in ROTATION_GROUPS:
        return week_index // ROTATION_PERIOD
    return week_index


def _select_other_group_article(group, target_date, schedule):
    """Phase 3 S8 — 그룹별 article 선택. 정렬된 후보 + occurrence cursor로 엄밀 회전.
    study_mode='all': three_tier_articles_{group}.json 법률 조문 키 전체 (조키 순 정렬).
    study_mode='whitelist': articles 리스트 (사용자 정의 순서 유지).
    Codex S5 PR-A 사소 권장 반영 — 해시 기반 → cursor 기반, 전체 후보 한 바퀴 보장."""
    wl = _load_study_whitelist()
    group_info = wl.get(group) or {}
    mode = group_info.get('study_mode', 'whitelist')

    if mode == 'all':
        cache = globals().setdefault('_other_art_cache', {})
        if group not in cache:
            suffix = '' if group == 'road' else f'_{group}'
            art_path = SCRIPT_DIR.parent / 'data' / f'three_tier_articles{suffix}.json'
            if not art_path.exists():
                cache[group] = None
            else:
                try:
                    with open(art_path, 'r', encoding='utf-8') as f:
                        cache[group] = json.load(f)
                except (json.JSONDecodeError, OSError) as e:
                    print(f"  ⚠️ three_tier_articles{suffix}.json 로드 실패: {e}")
                    cache[group] = None
        data = cache[group]
        if not data:
            return None
        raw_keys = list(((data.get('법률') or {}).get('조문') or {}).keys())
        arts = sorted(raw_keys, key=_jokey_order)
    else:
        raw = group_info.get('articles') or []
        arts = [a.get('article') if isinstance(a, dict) else a for a in raw if a]
        arts = [a for a in arts if a]

    if not arts:
        return None

    occurrence = _group_occurrence_index(group, target_date)
    return arts[occurrence % len(arts)]


def _other_group_label(group):
    """그룹 표시명 — study_whitelist의 label·name·group 폴백."""
    wl = _load_study_whitelist()
    info = wl.get(group) or {}
    return info.get('label') or info.get('name') or group


def _make_other_group_article_selection(group, jo):
    """다른 그룹 article selection. info·basis는 study_whitelist 메타로 최소 채움."""
    return {
        'card_type': 'article',
        'group': group,
        'jo': jo,
        'info': {},
        'basis': {
            'weight_score': 0,
            'category': _other_group_label(group),
            'admin_case_count': 0,
            'court_case_count': 0,
        },
    }


# ─── 2026-10-10 편성 v2: 화요일 '하위법령 카드'(sub_laws) 선정 ───────────────
TOPIC_BUNDLES_PATH = OUTPUT_DIR / 'topic_bundles.json'
SUB_LAWS_MAX = 4   # 카드당 하위조문 최대 수 (프롬프트 길이·가독성)


def _load_road_tier_map():
    """data/three_tier_map.json(road) → {법률_조키: 매핑 entry} 캐시."""
    cache = globals().setdefault('_road_tier_map_cache', {})
    if 'map' not in cache:
        path = SCRIPT_DIR.parent / 'data' / 'three_tier_map.json'
        try:
            data = json.loads(path.read_text(encoding='utf-8'))
            cache['map'] = {e.get('법률_조키'): e for e in (data.get('매핑') or [])}
        except (json.JSONDecodeError, OSError) as e:
            print(f"  ⚠️ three_tier_map.json 로드 실패: {e}")
            cache['map'] = {}
    return cache['map']


def _load_road_law_file():
    cache = globals().setdefault('_road_articles_file_cache', {})
    if 'data' not in cache:
        path = SCRIPT_DIR.parent / 'data' / 'three_tier_articles.json'
        try:
            cache['data'] = json.loads(path.read_text(encoding='utf-8'))
        except (json.JSONDecodeError, OSError) as e:
            print(f"  ⚠️ three_tier_articles.json 로드 실패: {e}")
            cache['data'] = {}
    return cache['data']


def _road_article_entry(law_type, jo):
    d = _load_road_law_file()
    return ((d.get(law_type) or {}).get('조문') or {}).get(str(jo))


def _article_body_text(art):
    """조문 entry → 항·호·목 포함 전문 텍스트."""
    if not art:
        return ''
    parts = [art.get('조문내용', '')]
    for h in (art.get('항') or []):
        if h.get('항내용'):
            parts.append(h['항내용'])
        for ho in (h.get('호') or []):
            if ho.get('호내용'):
                parts.append('  ' + ho['호내용'])
            for mo in (ho.get('목') or []):
                if mo.get('목내용'):
                    parts.append('    ' + mo['목내용'])
    return '\n'.join(p for p in parts if p.strip())


def _collect_sub_law_refs(leader_jo):
    """법률 조문의 위임 하위조문 목록 — three_tier_map의 조문전체_매핑 + 항별_매핑."""
    entry = _load_road_tier_map().get(str(leader_jo))
    if not entry:
        return []
    refs, seen = [], set()

    def _add(law_type, item):
        jo = str(item.get('조키') or '').strip()
        if not jo or (law_type, jo) in seen:
            return
        seen.add((law_type, jo))
        refs.append({'법령유형': law_type, '조키': jo,
                     '조문제목': item.get('조문제목', ''), 'role': ''})

    # 항별 직접 매핑 우선 — 조문전체_매핑은 단순 인용도 포함돼 뒤에 배치
    # (SUB_LAWS_MAX 절단 시 '위임 구체화' 조문이 먼저 살아남게 — Codex 코드리뷰)
    for hang in (entry.get('항별_매핑') or []):
        for item in (hang.get('시행령') or []):
            _add('시행령', item)
        for item in (hang.get('시행규칙_직접') or []):
            _add('시행규칙', item)
    for item in (entry.get('조문전체_매핑') or []):
        if item.get('법령유형') in ('시행령', '시행규칙'):
            _add(item['법령유형'], item)
    return refs


def _load_topic_bundles():
    cache = globals().setdefault('_topic_bundles_cache', {})
    if 'bundles' not in cache:
        try:
            data = json.loads(TOPIC_BUNDLES_PATH.read_text(encoding='utf-8'))
            cache['bundles'] = data.get('bundles') or []
        except (json.JSONDecodeError, OSError) as e:
            print(f"  ⚠️ topic_bundles.json 로드 실패: {e}")
            cache['bundles'] = []
    return cache['bundles']


def _sub_laws_schedule_entry(sel):
    entry = {
        'type': 'sub_laws', 'group': 'road', 'article': sel['jo'],
        'subs': [{'법령유형': s['법령유형'], '조키': s['조키']} for s in sel['subs']],
    }
    if sel.get('topic_id'):
        entry['topic_id'] = sel['topic_id']
    return entry


def _validate_scheduled_whitelists():
    """빌드 전 가드 — 출제 대상 그룹(tlspc·tkga)의 화이트리스트가 현행 조문과 일치하는지.
    법 개정 후 미동기화로 의도와 다른 조문이 출제되던 문제 차단 (2026-10-10 Codex 감사:
    보조법령 whitelist 제목 6건이 현행과 달랐음). 불일치 반환 → 호출자가 빌드 실패."""
    wl = _load_study_whitelist()
    errors = []
    for g in ('tlspc', 'tkga'):
        info = wl.get(g) or {}
        if info.get('study_mode', 'whitelist') != 'whitelist':
            continue
        path = SCRIPT_DIR.parent / 'data' / f'three_tier_articles_{g}.json'
        try:
            data = json.loads(path.read_text(encoding='utf-8'))
        except (json.JSONDecodeError, OSError):
            continue   # 자료 없으면 선정 단계에서 자연 실패 — 여기선 통과
        arts = (data.get('법률') or {}).get('조문') or {}
        for item in (info.get('articles') or []):
            if not isinstance(item, dict):
                continue
            jo = str(item.get('article') or '')
            title = (item.get('title') or '').strip()
            cur = ((arts.get(jo) or {}).get('조문제목') or '').strip()
            if not cur:
                errors.append(f"{g} 제{jo}조 — 현행 조문에 없음 (조문 이동·삭제 의심)")
            elif title and title != cur:
                errors.append(f"{g} 제{jo}조 — whitelist '{title}' ≠ 현행 '{cur}'")
    return errors


def _make_sub_laws_selection(target_date, articles, schedule, refs_override=None,
                              leader_override=None, topic_id=None):
    """화요일 하위법령 카드 선정 — 1순위: 전날(월) 조문의 위임 하위조문,
    폴백: topic_bundles 주차 회전. 하위조문 본문 로드까지 성공해야 selection 반환."""
    leader = leader_override
    refs = [dict(r) for r in (refs_override or [])]
    label = None
    if not refs:
        prev_key = (target_date - timedelta(days=1)).strftime('%Y-%m-%d')
        prev = schedule.get(prev_key)
        if isinstance(prev, dict):
            leader = prev.get('article')
        elif isinstance(prev, str):
            leader = prev
        if leader:
            refs = _collect_sub_law_refs(leader)
    if not refs:
        bundles = _load_topic_bundles()
        if bundles:
            week_index = (target_date - EPOCH).days // 7
            b = bundles[week_index % len(bundles)]
            leader = b.get('primary_article')
            refs = [dict(r) for r in (b.get('linked') or [])]
            topic_id = b.get('topic_id')
            label = b.get('label')
            print(f"  ℹ️ 전날 조문 하위법령 없음 — 주제 묶음 '{label}' 선정 (법 제{leader}조)")
    if not leader or not refs:
        return None

    subs = []
    for r in refs[:SUB_LAWS_MAX]:
        art = _road_article_entry(r.get('법령유형'), r.get('조키'))
        body = _article_body_text(art)
        if not body:
            continue
        subs.append({
            '법령유형': r['법령유형'],
            '조키': str(r['조키']),
            '조문제목': (art or {}).get('조문제목', '') or r.get('조문제목', ''),
            'role': r.get('role', ''),
            '본문': body,
        })
    if not subs:
        return None
    leader_info = articles.get(str(leader)) if isinstance(articles, dict) else None
    leader_info = leader_info if isinstance(leader_info, dict) else {}
    return {
        'card_type': 'sub_laws',
        'group': 'road',
        'jo': str(leader),
        'subs': subs,
        'topic_id': topic_id,
        'basis': {
            'weight_score': leader_info.get('weight_score', 0),
            'category': label or '하위법령 학습',
            'admin_case_count': 0,
            'court_case_count': 0,
        },
    }


def select_card_for_date(articles, target_date, schedule, indexes=None, pool_size=WEIGHT_POOL_SIZE):
    """Phase 3 S5: 평일 5장 multi-law 운영 모델 (WEEKDAY_SLOTS).
    - 월·수: 도교법 article — 가중치 풀에서 선정 (기존 stride)
    - 화: 도교법 case — 전날 article에 페어링
    - 목: 교특법 article — study_whitelist에서 선정
    - 금: 회전 (PR-A는 tkga 임시, PR-B에서 5법령 회전)
    schedule 형식: 옛 string (도교법 article) + 신규 dict {type, group, article, ...} 모두 호환."""
    if not articles:
        return None
    key = target_date.strftime('%Y-%m-%d')
    existing = schedule.get(key)

    # 옛 string 형식 호환 — 도교법 article로 해석
    if isinstance(existing, str) and existing in articles:
        return _make_article_selection(existing, articles)

    # 신규 dict 형식 — group 없으면 road 가정 (옛 dict 호환)
    if isinstance(existing, dict):
        ex_group = existing.get('group', 'road')
        ex_type = existing.get('type')
        # 하위법령 카드 재생성 — 저장된 subs로 결정론 재구성 (편성 v2)
        if ex_type == 'sub_laws' and ex_group == 'road':
            sel = _make_sub_laws_selection(
                target_date, articles, schedule,
                refs_override=existing.get('subs') or None,
                leader_override=existing.get('article'),
                topic_id=existing.get('topic_id'))
            if sel:
                return sel
            jo = existing.get('article')
            if jo and jo in articles:
                return _make_article_selection(jo, articles)
        # 실패 폴백으로 article이 박힌 날(원래 슬롯은 sub_laws) — 재생성 시 재시도
        if (ex_type == 'article' and existing.get('fallback_from_sub_laws')
                and ex_group == 'road'):
            sel = _make_sub_laws_selection(target_date, articles, schedule)
            if sel:
                schedule[key] = _sub_laws_schedule_entry(sel)
                return sel
        # 실패 폴백으로 article이 박힌 날(원래 슬롯은 case) — 재생성 시 판례 재시도.
        # (기존엔 실패가 schedule에 article로 영구 고정돼 재실행해도 판례를 다시 안 봄 —
        #  2026-10-10 교차검증. 성공 article 배정은 fallback_from_case가 없어 그대로 유지.)
        if (ex_type == 'article' and existing.get('fallback_from_case')
                and ex_group == 'road' and indexes is not None):
            sel = _try_case_selection(target_date, articles, schedule, indexes, pool_size)
            if sel:
                schedule[key] = {
                    'type': 'case',
                    'group': 'road',
                    'article': sel['jo'],
                    'source': sel['case']['source'],
                    'case_no': sel['case']['case_no'],
                }
                return sel
        if ex_type == 'case' and ex_group == 'road' and indexes is not None:
            sel = _try_case_selection(target_date, articles, schedule, indexes, pool_size)
            if sel:
                # 재선정 결과를 schedule에 반영 — 순회 선정이 저장된 조문·사건과 다른 것을
                # 고를 수 있어, 기록과 실제 노출 카드가 어긋나면 중복회피 이력도 어긋남 (Codex 권장)
                schedule[key] = {
                    'type': 'case',
                    'group': 'road',
                    'article': sel['jo'],
                    'source': sel['case']['source'],
                    'case_no': sel['case']['case_no'],
                }
                return sel
            # case 페어링 실패 → article 폴백
            jo = existing.get('article')
            if jo and jo in articles:
                return _make_article_selection(jo, articles)
        elif ex_type == 'article':
            jo = existing.get('article')
            if ex_group == 'road' and jo and jo in articles:
                return _make_article_selection(jo, articles)
            elif ex_group != 'road' and jo:
                return _make_other_group_article_selection(ex_group, jo)

    # 신규 배정 — WEEKDAY_SLOTS에서 슬롯 결정
    weekday = target_date.weekday()
    slot = WEEKDAY_SLOTS.get(weekday)
    if slot is None:
        return None
    if weekday == 3:
        slot = _resolve_thursday_slot(target_date)   # 격주: 교특법 / 특가법
    card_type, slot_group = slot

    # 화 — 하위법령 묶음 카드 (편성 v2). 소재 없으면 article 폴백(재시도 마커)
    if card_type == 'sub_laws' and slot_group == 'road':
        sel = _make_sub_laws_selection(target_date, articles, schedule)
        if sel:
            schedule[key] = _sub_laws_schedule_entry(sel)
            return sel
        jo = _select_article_stride(articles, target_date, schedule, pool_size)
        schedule[key] = {'type': 'article', 'group': 'road', 'article': jo,
                         'fallback_from_sub_laws': {'reason': 'no_sub_refs'}}
        return _make_article_selection(jo, articles)

    if slot_group == 'road':
        if card_type == 'case' and indexes is not None:
            sel = _try_case_selection(target_date, articles, schedule, indexes, pool_size)
            if sel:
                schedule[key] = {
                    'type': 'case',
                    'group': 'road',
                    'article': sel['jo'],
                    'source': sel['case']['source'],
                    'case_no': sel['case']['case_no'],
                }
                return sel
            # case 페어링 실패 → article 폴백
        # 도교법 article (월·수 또는 case 페어링 실패)
        jo = _select_article_stride(articles, target_date, schedule, pool_size)
        entry = {'type': 'article', 'group': 'road', 'article': jo}
        if card_type == 'case':
            # 원래 슬롯은 case였다는 표식 — 재생성 시 판례 재시도 트리거
            entry['fallback_from_case'] = {'reason': 'selection_failed'}
        schedule[key] = entry
        return _make_article_selection(jo, articles)

    # 다른 그룹 article (목·금) — slot_group=None이면 회전(금요일)에서 동적 결정
    resolved_group = slot_group or _resolve_rotation_group(target_date)
    jo = _select_other_group_article(resolved_group, target_date, schedule)
    if jo:
        schedule[key] = {'type': 'article', 'group': resolved_group, 'article': jo}
        return _make_other_group_article_selection(resolved_group, jo)
    # 자료 없는 그룹 (study_whitelist 누락·articles 빈 배열 등) — 미배정
    print(f"  ⚠️ 그룹 '{resolved_group}' 자료 없음 — schedule 미배정")
    return None


def find_resources(jo, indexes, category=None, jo_title=''):
    """조문 → 해설 + 행정심판례 + 대법원 판례 + 주제 실무자료 (자료 균형)."""
    law_entry = indexes['law'].get(jo)
    law_comment = law_entry.get('content') if isinstance(law_entry, dict) else None

    # 행정심판례 — 잘린 판례("이하 생략")는 후순위 (원본 cases.json의 OPEN API 잘림 대응)
    admin_pool = []
    for cn in (indexes['cases'].get(jo, []) or [])[:CAND_ADMIN * 3]:
        ex = indexes['excerpts'].get(cn)
        if not ex:
            continue
        reasoning = ex.get('reasoning', '')
        admin_pool.append(('이하 생략' in reasoning, {
            'type': 'admin',
            'case_no': cn,
            'title': ex.get('title', ''),
            'date': ex.get('date', ''),
            'court': ex.get('court', ''),
            'result': ex.get('result', ''),
            'full_text': reasoning,
        }))
    admin_pool.sort(key=lambda x: x[0])  # 안 잘린 판례(False) 먼저
    admin_cases = [c for _, c in admin_pool[:CAND_ADMIN]]

    court_cases = []
    for cid in (indexes['court_index'].get(jo, []) or [])[:CAND_COURT * 3]:
        cd = indexes['court_data'].get(cid)
        if not cd:
            continue
        court_cases.append({
            'type': 'court',
            'case_no': cd.get('case_no', cid),
            'case_name': clean_case_title(cd.get('case_name', '')),
            'date': cd.get('date', ''),
            'court': cd.get('court', ''),
            'full_text': cd.get('ruling', ''),
        })
        if len(court_cases) >= CAND_COURT:
            break

    # 주제 실무자료(수사실무·사고판례집) 청크 선정 — 점수식 (R14-1c, Codex 반영):
    # 직접 인용 +2 / 청크 제목에 조문 제목어 +2 / 카테고리 일치 +1·충돌 -1 /
    # keywords 3개 이상(여러 주제 잡탕 청크) -1. 합계 2점 이상만 채택(0개 허용).
    # 범위 표기(range_articles)는 조문군 분류 언급일 뿐이라 가점하지 않는다.
    # 카테고리는 조문별 품질이 불안정('미분류' 다수)해 보조 신호로만 쓴다.
    # 임계값 2 — 평가셋 검증에서 3은 미분류 조문(어린이보호구역 등)의 관련
    # 청크까지 탈락시켰다. 무관 청크는 2에서도 제외됨(피드백 7·8 차단 유지).
    # 조문 제목어 — 법률 제목 형식어(금지·의무 등)는 너무 넓어 제외 (Codex 반영).
    _TITLE_STOP = {'금지', '의무', '관리', '지정', '기준', '특례', '제한', '조치'}
    title_words = [w for w in re.split(r'[\s·,()/-]+', jo_title or '')
                   if len(w) >= 2 and w not in _TITLE_STOP]
    topic_refs = []
    for chunk in indexes.get('topic_docs', []):
        kws = chunk.get('keywords', []) or []
        ctitle = chunk.get('title', '') or ''
        score = 0
        if jo in chunk.get('articles', []):              # 직접·단독 인용
            score += 2
        if title_words and any(w in ctitle for w in title_words):  # 제목에 조문 제목어
            score += 2
        if category and category != '미분류':            # 카테고리 — 보조 신호
            if category in kws:
                score += 1
            elif kws:
                score -= 1
        if len(kws) >= 3:                                # 여러 주제 잡탕 청크 — 약한 감점
            score -= 1
        if score >= 2:
            topic_refs.append((score, chunk))
    topic_refs.sort(key=lambda x: -x[0])
    topic_docs = [c for _, c in topic_refs[:MAX_TOPIC_CHUNKS]]

    # S7: 조문 연혁 변화 — meaningful_diffs.json에서 해당 조문의 의미 있는 변화 추출.
    # F2 적용된 자료라 옛 의미는 이미 제외됨. 최신 MAX_HISTORY_CHANGES건만 선택.
    history_changes = []
    md_entries = indexes.get('meaningful_diffs', {}).get(jo, [])
    if md_entries:
        sorted_md = sorted(md_entries, key=lambda r: r.get('공포일자', ''), reverse=True)
        def _meaningful_kw(kws):
            out = []
            for k in kws or []:
                if re.fullmatch(r'\d+', str(k)):
                    continue
                if k in ('개정', '신설', '삭제', '본조'):
                    continue
                out.append(str(k))
                if len(out) >= HISTORY_KEYWORD_LIMIT:
                    break
            return out
        # Codex 권장 3: 키워드 비어있는 항목은 후순위 — 학습 가치 낮은 라인 회피.
        # 1차로 충분한 키워드 있는 변화부터 채우고, 부족하면 빈 키워드 변화로 채움.
        candidates = []
        for r in sorted_md:
            added_kw = _meaningful_kw(r.get('주요추가', []))
            removed_kw = _meaningful_kw(r.get('주요삭제', []))
            candidates.append({
                '공포일자': r.get('공포일자', ''),
                '변경유형': r.get('변경유형', ''),
                '추가어': added_kw,
                '삭제어': removed_kw,
                '_has_kw': bool(added_kw or removed_kw),
            })
        with_kw = [c for c in candidates if c['_has_kw']][:MAX_HISTORY_CHANGES]
        if len(with_kw) < MAX_HISTORY_CHANGES:
            without = [c for c in candidates if not c['_has_kw']]
            with_kw.extend(without[:MAX_HISTORY_CHANGES - len(with_kw)])
        for c in with_kw:
            c.pop('_has_kw', None)
            history_changes.append(c)

    return {
        'law_comment': law_comment,
        'admin_cases': admin_cases,
        'court_cases': court_cases,
        'topic_docs': topic_docs,
        'history_changes': history_changes,   # S7
        # PR-H5-β: 조문 원문(항·호 포함) — 할루시네이션 방지를 위한 사실 기준
        # (이전엔 LLM이 제목과 해설집만 보고 oneliner·explanation을 추측 → 본문에 없는
        # 키워드를 끌어오는 사실 오류 발생. 예: 제150조 카드가 '음주측정거부' 언급)
        'article_text': indexes['law_articles'].get(jo, ''),
    }


def _normalize_date(d):
    """날짜를 YYYYMMDD 8자리로 정규화. 형식 깨지면 None (조용히 통과 방지)."""
    if d is None:
        return None
    if not isinstance(d, str):
        try:
            return d.strftime('%Y%m%d')
        except AttributeError:
            return None
    s = re.sub(r'\D', '', d)   # 숫자만 추출
    return s if re.fullmatch(r'\d{8}', s) else None


def find_recent_revision(jo, revisions, target_date=None):
    """target_date 시점 기준 이미 시행된 개정 중 가장 최근 것을 반환 (F1).
    조문시행일자 우선(부칙별도시행일 대응), 없으면 버전 시행일자.
    Codex 권장: 후보 모아 eff 내림차순 정렬해서 첫 항목 — 정렬 전제 안전화."""
    if not revisions:
        return None, None
    target_str = _normalize_date(target_date)
    candidates = []
    for v in revisions.get('버전들', []):
        v_eff = v.get('시행일자', '') or ''
        for art in v.get('변경조문', []):
            if art.get('매핑법률조문') != jo:
                continue
            eff = (art.get('조문시행일자') or v_eff or '').strip()
            eff_norm = _normalize_date(eff)
            if target_str and eff_norm and eff_norm > target_str:
                continue   # 미래 시행 예정 — 카드 날짜엔 아직 적용되지 않음
            candidates.append((eff_norm or '00000000', v, art))
    if not candidates:
        return None, None
    candidates.sort(key=lambda x: x[0], reverse=True)
    _, v, art = candidates[0]
    return v, art


# '최근 개정' 뱃지 기준 — 카드 기준일 이전 180일 이내 시행된 개정만 최근으로 표시.
# (기존엔 개정 '존재' 여부만 봐서 2011년 개정도 true — 운영 99일 road 카드 58/59 오표시.
#  2026-10-10 Codex 교차검증 확정 버그. 조회와 판정을 분리: 오래된 개정 정보 자체는 유지.)
RECENT_REVISION_DAYS = 180


def _is_recent_revision(version, art, target_date, days=RECENT_REVISION_DAYS):
    eff = _normalize_date((art or {}).get('조문시행일자') or (version or {}).get('시행일자'))
    if not eff:
        return False
    t = _normalize_date(target_date) or datetime.now().strftime('%Y%m%d')
    try:
        eff_d = datetime.strptime(eff, '%Y%m%d')
        t_d = datetime.strptime(t, '%Y%m%d')
    except ValueError:
        return False
    return 0 <= (t_d - eff_d).days <= days


# ─── Gemini API ──────────────────────────────────────────────

def _call_fallback_model(prompt, temperature, timeout):
    """주 모델 소진 시 폴백 모델 호출. 2026-12-16: 12-04·12-08 보류는 폴백 1회(20초)마저 같은
    장애에 걸린 것 — 재시도 2회(20·60초)로 늘리되 남은 예산이 없으면 호출하지 않는다."""
    remaining = _remaining_budget()
    if remaining is not None and remaining < 30:
        print(f"    ⏱️ 시간 예산 부족({remaining:.0f}초) — 폴백 모델 호출 생략")
        return None
    print(f"    🔁 폴백 모델({GEMINI_FALLBACK_MODEL})로 재시도")
    return call_gemini_api(prompt, temperature, timeout,
                           max_retries=2, backoff=(20, 60),
                           model=GEMINI_FALLBACK_MODEL)


def call_gemini_api(prompt, temperature=0.2, timeout=GEMINI_TIMEOUT,
                    max_retries=3, backoff=(20, 60, 120), model=None,
                    expect_json=True):
    if not GEMINI_API_KEY:
        return None
    url = GEMINI_URL.format(model=model or GEMINI_MODEL, key=GEMINI_API_KEY)
    body = {
        "contents": [{"parts": [{"text": prompt}]}],
        "generationConfig": {"temperature": temperature, "maxOutputTokens": 16384},
    }
    json_retried = False
    for attempt in range(max_retries + 1):
        remaining = _remaining_budget()
        if remaining is not None and remaining < 10:
            print("    ⏱️ 시간 예산 소진 — Gemini 호출 중단")
            return None
        req_timeout = timeout if remaining is None else max(10, min(timeout, int(remaining)))
        try:
            resp = requests.post(url, json=body, timeout=req_timeout)
            resp.raise_for_status()
            data = resp.json()
            cands = data.get('candidates', [])
            if not cands:
                return None
            first = cands[0]
            fr = first.get('finishReason', '')
            if fr and fr not in ('STOP', 'FINISH_REASON_STOP'):
                print(f"    ⚠️ finishReason={fr}")
            parts = first.get('content', {}).get('parts', [])
            if not parts:
                return None
            text = parts[0].get('text', '').strip()
            # 2026-12-16: 과부하 때 HTTP 200으로 '{' 한 글자 같은 불완전 JSON이 와서 폴백까지 무효가 됨
            # (12-04·12-08 보류). 호출자 파싱 실패 전에 같은 모델로 1회만 재요청.
            if expect_json and not json_retried and attempt < max_retries and not _looks_like_json(text):
                json_retried = True
                print(f"    ⚠️ 응답 JSON 불완전({len(text)}자) — 1회 재요청")
                time.sleep(5)
                continue
            return text
        except requests.HTTPError as e:
            status = e.response.status_code if e.response is not None else 0
            if (status == 429 or 500 <= status < 600) and attempt < max_retries:
                wait = backoff[min(attempt, len(backoff) - 1)]
                if _wait_within_budget(wait, f"status={status}", attempt, max_retries):
                    continue
                return None
            print(f"    ⚠️ Gemini 실패 (status={status})")
            # 폴백은 일시 장애(429·5xx)와 모델명 소멸(404)에만 — 400/401/403은 폴백 무의미 (Codex)
            if (model is None and GEMINI_FALLBACK_MODEL and GEMINI_FALLBACK_MODEL != GEMINI_MODEL
                    and (status in (429, 404) or 500 <= status < 600)):
                return _call_fallback_model(prompt, temperature, timeout)
            return None
        except requests.RequestException as e:
            # 타임아웃·연결오류 등 네트워크 예외도 재시도 (HTTP 429/5xx와 동일 취급)
            if attempt < max_retries:
                wait = backoff[min(attempt, len(backoff) - 1)]
                if _wait_within_budget(wait, f"네트워크 오류 {type(e).__name__}", attempt, max_retries):
                    continue
                return None
            print(f"    ⚠️ 네트워크 오류 (재시도 소진): {type(e).__name__}")
            if model is None and GEMINI_FALLBACK_MODEL and GEMINI_FALLBACK_MODEL != GEMINI_MODEL:
                return _call_fallback_model(prompt, temperature, timeout)
            return None
        except (KeyError, IndexError, ValueError) as e:
            print(f"    ⚠️ 응답 파싱 실패: {type(e).__name__}")
            return None
    return None


def _strip_codeblock(text):
    return re.sub(r'^```(?:json)?\s*|\s*```$', '', text.strip(), flags=re.MULTILINE).strip()


def _trim_to_sentence(text, max_len):
    """max_len 초과 시 마지막 문장 종결 부호(. ? ! 。)까지만 보존.
    종결 부호가 max_len의 절반(50%) 이전에만 있으면 그냥 max_len에서 자름 — 너무 짧게 자르지 않기."""
    if not isinstance(text, str) or len(text) <= max_len:
        return text
    trimmed = text[:max_len]
    best = -1
    for ch in ('.', '。', '!', '?', '?'):
        idx = trimmed.rfind(ch)
        if idx > best:
            best = idx
    if best >= max_len * 0.5:
        return trimmed[:best + 1]
    return trimmed


# ─── 콘텐츠 생성 (보수화 프롬프트) ──────────────────────────────────────────────

def _build_context(jo, jo_title, version, resources):
    # 섹션 머리표는 자연스러운 이름으로 — LLM이 '자료 N' 같은 내부 라벨을
    # 답변에 그대로 노출하던 문제(R12-C)를 원천 차단.
    parts = [f"[조문] 도로교통법 제{jo}조 {jo_title}".strip()]

    # PR-H5-β: [조문 원문] — oneliner·explanation의 사실 기준. LLM이 본문에 없는 키워드를
    # 끌어오는 할루시네이션(예: 제150조 카드에 '음주측정거부' 언급)을 차단하기 위해 명시 전달.
    article_text = resources.get('article_text') or ''
    if article_text:
        parts.append(
            "[조문 원문 — 항·호 전문]\n"
            "(★ oneliner·explanation은 이 본문에 명시된 처벌 대상·행위 유형·키워드만 사용한다.\n"
            "  해설집·판례·실무자료에 다른 조문의 내용이 등장하더라도 이 카드의 oneliner·explanation에\n"
            "  옮기지 않는다. 본문에 없는 단어는 쓰지 말 것.)\n"
            f"{article_text}"
        )

    if version:
        parts.append(
            "[이 조문의 최근 개정 정보]\n"
            f"법령유형: {version.get('법령유형', '')}\n"
            f"공포일자: {version.get('공포일자', '')} / 시행일자: {version.get('시행일자', '')}\n"
            f"제개정구분: {version.get('제개정구분', '')}\n"
            "[제개정 이유 원문]\n"
            f"{version.get('제개정이유', '').strip()}"
        )

    if resources['law_comment']:
        parts.append(f"[도로교통법 해설집 — 제{jo}조]\n{resources['law_comment']}")

    if resources['admin_cases']:
        blocks = []
        for c in resources['admin_cases']:
            blocks.append(
                f"- 사건번호 {c['case_no']} | {c['court']} | 결과: {c['result']}\n"
                f"  제목: {c['title']}\n"
                f"  이유: {c['full_text'][:CASE_CONTEXT_CHARS]}"
            )
        parts.append("[관련 행정심판례]\n" + '\n\n'.join(blocks))

    if resources['court_cases']:
        blocks = []
        for c in resources['court_cases']:
            blocks.append(
                f"- 사건번호 {c['case_no']} | {c['court']} ({c['date']})\n"
                f"  사건명: {c['case_name']}\n"
                f"  판결요지: {c['full_text'][:CASE_CONTEXT_CHARS]}"
            )
        parts.append("[관련 판례 (대법원·하급심)]\n" + '\n\n'.join(blocks))

    if resources.get('topic_docs'):
        blocks = []
        for t in resources['topic_docs']:
            blocks.append(f"- 출처: {t['doc_id']} — {t['title']}\n  {t['content'][:1100]}")
        parts.append(
            "[실무 참고자료 (수사실무연구·사고조사판례집)]\n"
            "(실무 쟁점·사례 참고용. 사건번호 인용 대상 아님)\n"
            + '\n\n'.join(blocks)
        )

    # S7: 조문 연혁 변화 — 현행 의미 시점 이후의 의미 있는 변화만 (F2 적용 자료)
    if resources.get('history_changes'):
        change_lines = []
        for h in resources['history_changes']:
            date = h.get('공포일자', '?')
            # YYYYMMDD → YYYY.MM.DD
            if isinstance(date, str) and len(date) == 8 and date.isdigit():
                date = f"{date[:4]}.{date[4:6]}.{date[6:8]}"
            line = f"- {date} {h.get('변경유형', '')}"
            if h.get('추가어'):
                line += f" / 추가: {', '.join(h['추가어'])}"
            if h.get('삭제어'):
                line += f" / 삭제: {', '.join(h['삭제어'])}"
            change_lines.append(line)
        parts.append(
            "[조문 연혁 변화 — 현행 의미 시점 이후의 의미 있는 개정]\n"
            "(아래 변화 중에서만 history_evolution을 작성. 다른 시점·다른 조문 인용 금지)\n"
            + '\n'.join(change_lines)
        )

    return '\n\n'.join(parts)


def generate_learning_content(jo, jo_title, version, resources, ban_themes=None):
    context = _build_context(jo, jo_title, version, resources)
    # 2026-10-18: 키워드 누출로 기각된 뒤 1회 재생성할 때 — 금지 주제를 명시해 재발 차단
    # (3.8-flash가 벌칙 조문 해설에 다른 조문 소관 처벌 사유를 끌어오는 사례: 10/12 제156조)
    ban_block = ''
    if ban_themes:
        ban_block = ('\n0-2. ★★★ 재생성 지시 — 직전 생성이 다음 주제를 본문 범위 밖에서 언급해 '
                     f'기각되었다: {", ".join(ban_themes)}. 이 주제들과 그 유의어를 카드의 어떤 '
                     '필드에도 절대 쓰지 않는다. 이 조문 본문에 명시된 내용만으로 작성한다.\n')
    has_cases = bool(resources['admin_cases'] or resources['court_cases'])
    if has_cases:
        path = ('이 조문에는 직접 관련된 판례가 제공되었다. analysis_type을 "case"로 하고, '
                'related_cases를 채우며 case_analysis는 규칙 5대로 사건을 요약 분석한다.')
    else:
        path = ('이 조문에는 직접 관련된 판례가 제공되지 않았다. analysis_type을 "commentary"로 하고, '
                'related_cases는 []로 둔다. case_analysis는 해설집과 실무 참고자료에서 이 조문 학습의 '
                '핵심을 골라 충실히 가르치는 "학습 해설"로 쓴다(700~1000자). 판례가 없다는 사실은 '
                '언급하지 않는다 — 해설집은 경찰 교육용 정식 자료이므로 그것만으로 완결된 학습이 되게 한다. '
                '특정 사건번호(예: 2017도1234)는 인용하지 않는다 — 펼쳐볼 판례 자료가 없으므로 '
                '법리·기준 중심으로 서술한다.')

    prompt = f"""당신은 한국도로교통공단 교수의 학습 콘텐츠 작성자입니다. 교수들이 매일 아침 읽는 자료이므로 정확성이 최우선입니다.

[작성 규칙 — 위반 시 자료 신뢰도 훼손, 반드시 지킬 것]
0. ★★★ 사실 정확성 절대 규칙 — oneliner·explanation·case_analysis·key_issues·study_points
   ·teaching_application·related_cases 모든 출력 필드에서, [조문 원문] 섹션 본문에 명시된
   처벌 대상·행위 유형·키워드만 사용한다. 해설집·판례·실무자료에 다른 조문의 내용(예:
   음주측정거부, 무면허, 사고미조치 등)이 나오더라도, 이 조문 본문에 없으면 그 키워드를
   카드 어디에도 적지 않는다. 사전 학습 지식으로 추측·연결 금지.
0-1. ★★ 판례 미스매치 처리 — [관련 판례]에 들어온 판례가 옛 조문번호 인용 때문에 잘못
   매칭됐을 수 있다. 판례의 **핵심 쟁점**(죄명·처벌 사유)이 [조문 원문]에 등장하지 않는
   사유라면, 그 판례는 case_analysis·related_cases에서 **제외**한다. 분석하지 말고 빼라.
   판례가 모두 부적합이면 case_analysis는 commentary 경로(해설집 기반)로 작성.{ban_block}
1. 아래 원본 자료에 명시된 사실만 사용한다. 자료에 없는 수치·기간·해석·사례는 추가하지 않는다.
2. 확실하지 않은 부분은 생략한다. 추측·일반론을 적느니 생략하는 것이 낫다.
3. 법률 용어는 자료의 결정문·판결문·해설집 표현을 그대로 쓴다. 일상어로 의역하지 않는다.
4. 인용 사건번호는 [관련 행정심판례]·[관련 판례] 섹션에 있는 것만 쓴다.
   [도로교통법 해설집]·[실무 참고자료] 본문 안에 등장하는 사건번호는 case_analysis를
   비롯해 어디에도 절대 쓰지 않는다 — 그 판례 전문이 카드에 없어 펼쳐볼 수 없기 때문이다.
5. case_analysis가 판례 분석일 때: 사건당 2~3문장으로 간결히 요약한다
   (어떤 처분/기소 → 핵심 쟁점 → 결론과 근거). 결정문·판결문을 길게 옮기지 말 것.
   사건이 둘 이상이면 '1) 사건번호 — …', '2) 사건번호 — …'로 번호 문단을 나눈다.
6. 단정·일반화 표현 금지. 판례의 결론은 그 사건의 특정 사실관계에 한정된다.
   '항상'·'무관하게'·'반드시'·'모든 경우'·'예외 없이' 같은 일반화는 자료가 명확히 그렇게
   규정할 때만 쓴다. 불명확하면 '~될 수 있다'·'~한 경우' 등 유보적 표현을 쓴다.
7. 이 조문(제{jo}조)의 핵심 주제와 직접 관련된 판례만 related_cases·case_analysis에 넣는다.
   조문을 관계법령으로 한 번 언급한 정도이거나 사건 본질이 다른 주제면 제외한다.
8. ★출력에 내부 라벨을 절대 노출하지 않는다 — '자료 1/2/3'·'[자료 N]'·'원본 자료'·
   '제시된 자료' 같은 표현 금지. 출처를 밝힐 땐 '해설집에 따르면'·'수사실무 자료에서는'
   처럼 자연스러운 이름으로 쓴다.
9. ★메타 서술 금지 — '관련 판례가 없습니다'·'판례가 제시되지 않았습니다'·'판례 없음'처럼
   자료의 유무를 설명하는 문장을 절대 쓰지 않는다. 판례가 없으면 그 사실을 언급하지 말고
   곧장 해설집 내용으로 충실히 가르친다.
10. ★case_analysis는 통짜로 쓰지 않는다 — 의미 단위로 문단을 나누고 문단과 문단 사이를
   빈 줄(줄바꿈 2개)로 구분한다. 한 문단은 3~5문장을 넘지 않게 한다. 기간·요건처럼
   열거되는 내용(예: 결격기간 1년/2년/3년/5년 사유)은 각 항목을 줄바꿈해 나열한다.
11. ★reference_digest — [원본 자료]의 해설집·실무 참고자료 중 이 조문 주제와 직접
   관련된 자료를 출처별로 2~3문장(150~250자)으로 요약한다. ★단 oneliner·explanation
   (조문의 기본 설명)과 겹치는 '조문 요약'을 되풀이하지 말고, 그것을 넘어선 추가·심화
   학습 내용 — 구체적 판례·분쟁 사례·예외·세부 기준 등 — 을 담는다(해설집은 보통
   조문 요약을 먼저 쓰고 그 뒤에 판례·쟁점을 서술하므로 그 뒷부분을 활용한다).
   자료에 실제 판례번호가 나오면 요약에 포함한다(없으면 생략, 지어내지 말 것).
   직접 관련 없는 자료는 배열에 넣지 말고 본문에서도 언급하지 않는다. 관련 자료가
   없으면 빈 배열 []. 최대 3개. 원문을 그대로 베끼지 말고 읽기 쉽게 정리한다.
12. ★history_evolution — [조문 연혁 변화] 섹션이 제공된 경우에만 작성한다.
   그 섹션에 제시된 변경 중 학습 가치가 가장 높은 1~2개를 골라
   "언제 무엇이 어떻게 바뀌었는지" 200자 이내로 요약한다. 예: "2018-12-24
   혈중알코올농도 처벌기준이 0.05%→0.03%로 강화(윤창호법)". 섹션에 없는 시점·다른
   조문 개정은 절대 인용하지 않는다. 섹션이 없거나 비어 있으면 빈 문자열 "".

[이 카드의 작성 경로]
{path}

[원본 자료]
{context}

[출력 — 아래 JSON만. 마크다운 코드블록·설명 없이]
{{
  "status": "ok",
  "analysis_type": "case 또는 commentary (위 작성 경로대로)",
  "oneliner": "조문 핵심 한 줄 (50자 이내, 의무·금지·기준 중심. 개정 내용을 단정 요약하지 말 것)",
  "explanation": "조문 해설 (200자 이내, 해설집 또는 조문 자체 기반. 근거 없는 서술 금지)",
  "source_article": "도로교통법 제{jo}조",
  "case_analysis": "analysis_type=case면 사건별 요약 분석(사건당 300~400자, 사건 수만큼) / commentary면 해설집 기반 학습 해설(600~900자). 의미 단위 문단으로 — 문단 사이 빈 줄, 통짜 금지",
  "teaching_application": "교통안전교육 적용 (150자 이내, 어떤 교육·강의에서 어떻게 활용할지. '교육'·'강의'·'수강생' 등 단어 포함)",
  "related_cases": [
    {{"case_no": "사건번호", "type": "admin 또는 court", "title": "사건 제목·사건명 요약", "result": "결과(인용/기각/유죄/무죄/파기 등)", "lesson": "이 사건의 학습 포인트 1줄 (60자 이내)"}}
  ],
  "key_issues": ["핵심 쟁점 1 (60자 이내)", "핵심 쟁점 2 (60자 이내)"],
  "study_points": ["강의 활용 포인트 1 (80자 이내)", "강의 활용 포인트 2 (80자 이내)"],
  "reference_digest": [
    {{"source": "자료 출처(예: 도로교통법 해설집 / 교통범죄수사실무연구)", "summary": "이 조문 주제와 직접 관련된 핵심만 2~3문장(150~250자)으로 정리", "relevance": "조문 주제와의 관련성 한 줄"}}
  ],
  "history_evolution": "조문 연혁 변화 섹션이 있을 때만 200자 이내 — 학습 가치 큰 1~2개 변화 (언제·무엇이·어떻게). 섹션 없거나 비어 있으면 \"\""
}}

자료가 학습 콘텐츠 작성에 부족하면: {{"status": "skip", "reason": "이유"}}
"""
    response = call_gemini_api(prompt, temperature=0.2)
    if response is None:
        return None
    try:
        return json.loads(_strip_codeblock(response))
    except json.JSONDecodeError as e:
        print(f"    ⚠️ JSON 파싱 실패: {e}")
        print(f"    raw: {response[:200]}")
        return None


def verify_content(generated, jo, resources):
    """코드 자기검증."""
    if not generated or generated.get('status') != 'ok':
        return 'SKIP_NO_CONTENT'

    expected_jo = f'제{jo}조'
    for field in ('oneliner', 'explanation', 'source_article', 'teaching_application'):
        v = generated.get(field, '')
        if not isinstance(v, str) or not v.strip():
            return f'FAIL_field_empty:{field}'
    # case_analysis는 제공된 판례가 0건일 때만 비어도 허용 (R9-6 — 해설집 기반 카드)
    ca = generated.get('case_analysis', '')
    if not isinstance(ca, str):
        return 'FAIL_field_empty:case_analysis'
    has_cases = bool(resources['admin_cases'] or resources['court_cases'])
    if not ca.strip() and has_cases:
        return 'FAIL_field_empty:case_analysis'

    if expected_jo not in generated['source_article']:
        return f'FAIL_source_article:expected={expected_jo}'

    # case_analysis 한도 2000자 — 카드 최대 4건(MAX_ADMIN+COURT) × 사건당 약 400~500자.
    # flash는 사건별 문단으로 충실히 분석하므로 사건 수에 비례해 길어지는 게 정상.
    limits = {'oneliner': 90, 'explanation': 320, 'case_analysis': 2000, 'teaching_application': 220}
    for f, lim in limits.items():
        if len(generated.get(f, '')) > lim:
            return f'FAIL_{f}_too_long:{len(generated.get(f, ""))}'

    if not any(kw in generated['teaching_application'] for kw in TEACHING_KEYWORDS):
        return f'FAIL_teaching_no_keyword'

    # 인용 사건번호 검증 (행정심판 + 대법원 통합)
    case_dates = {c['case_no']: c.get('date', '')
                  for c in resources['admin_cases'] + resources['court_cases']}
    allowed = set(case_dates)
    rc = generated.get('related_cases', [])
    if not isinstance(rc, list):
        return 'FAIL_related_cases_not_list'
    # 자료에 없는 사건번호(해설집 본문 인용 등)는 그 항목만 제외하고 카드는 살림 (R9)
    clean_rc = []
    for c in rc:
        if not isinstance(c, dict):
            continue
        cn = c.get('case_no', '')
        if cn and cn not in allowed:
            continue
        clean_rc.append(c)
    generated['related_cases'] = clean_rc

    for lf in ('key_issues', 'study_points'):
        items = generated.get(lf, [])
        if not isinstance(items, list):
            return f'FAIL_{lf}_not_list'
        for j, it in enumerate(items):
            if not isinstance(it, str) or not it.strip():
                return f'FAIL_{lf}_invalid:{j}'

    # R7-6/R12: 위험 일반화·메타 라벨 검사 대상 — 화면 노출 텍스트 전체
    # (teaching_application·related_cases 제목/교훈 포함 — Codex 지적).
    rc_text = ' '.join(
        ((c.get('title', '') or '') + ' ' + (c.get('lesson', '') or ''))
        for c in (generated.get('related_cases', []) or []) if isinstance(c, dict))
    scan = ' '.join([
        generated.get('oneliner', ''),
        generated.get('explanation', ''),
        generated.get('case_analysis', ''),
        generated.get('teaching_application', ''),
        ' '.join(generated.get('key_issues', []) or []),
        ' '.join(generated.get('study_points', []) or []),
        rc_text,
    ])
    for w in HARD_GENERALIZATIONS:
        if w in scan:
            return f'FAIL_overgeneralization:{w}'

    # R12-C: 내부 라벨·메타 서술 차단 — '[자료 N]'·'판례 없음'·'판례가 제시되지 않' 등은
    # 생성이 자료를 안 쓰고 메타 설명만 한 결함. 검출 시 검증 실패 처리.
    for pat in (r'\[자료', r'원본\s*자료', r'제시된\s*자료', r'판례\s*없음',
                r'판례[^.,\n]{0,12}제시되지\s*않', r'관련[^.,\n]{0,4}판례[^.,\n]{0,4}없'):
        if re.search(pat, scan):
            return f'FAIL_meta_label:{pat}'

    # R12-D: case_analysis가 자료에 없는 사건번호를 인용하면 실패 — 전문 펼침 불가 +
    # analysis_type 오분류(인용 판례가 있는데 commentary로 표시되는 것) 방지.
    cited = set(re.findall(r'\d{4}[가-힣]{1,3}\d+', generated.get('case_analysis', '')))
    unknown = cited - allowed
    if unknown:
        return f'FAIL_uncited_case:{sorted(unknown)[0]}'

    # R12-C: 해설집이 있는데 case_analysis가 빈약하면 실패 (품질 게이트)
    if resources['law_comment'] and len(generated.get('case_analysis', '').strip()) < 200:
        return 'FAIL_thin_analysis'

    # R13-C(Codex): case_analysis가 길면 의미 단위 문단(빈 줄 구분)으로 나뉘어야 함 —
    # 프롬프트 규칙만으론 LLM이 통짜로 출력하기도 해 검증으로 강제 (피드백 ⑤ 05-19).
    ca_text = generated.get('case_analysis', '').strip()
    if len(ca_text) >= 400 and '\n\n' not in ca_text:
        return 'FAIL_case_analysis_not_paragraphed'

    # R16: reference_digest — 참고자료 요약(배열). 선택 필드라 None/누락은 빈 배열로
    # 흡수, list가 아니면 FAIL. 출처(source)·요약(summary)이 없거나, source가 알려진
    # 자료 종류(해설집·수사실무연구·사고조사판례집)가 아니면 그 항목 제외 — LLM이
    # 원본에 없는 출처를 지어내는 것 차단. 3개 초과는 절단 (Codex 코드검증 반영).
    rd = generated.get('reference_digest') or []
    if not isinstance(rd, list):
        return 'FAIL_reference_digest_not_list'
    _SRC_KEYWORDS = ('해설', '수사실무', '실무연구', '사고조사', '판례집')
    clean_rd = []
    for item in rd:
        if not isinstance(item, dict):
            continue
        summ = str(item.get('summary', '') or '').strip()
        src = str(item.get('source', '') or '').strip()
        if not summ or not src:
            continue
        if not any(kw in src for kw in _SRC_KEYWORDS):
            continue   # 알려진 자료 출처가 아님 — 지어낸 출처로 보고 제외
        # 길이 초과 시 마지막 문장 종결 부호까지만 — 문장 중간 잘림 방지 (피드백 2026-05-21)
        trimmed = _trim_to_sentence(summ, 400)
        clean_rd.append({'source': src, 'summary': trimmed,
                         'relevance': str(item.get('relevance', '') or '').strip()})
    generated['reference_digest'] = clean_rd[:3]

    # S7: history_evolution 검증 — 신규 필드. 누락은 ''로 보정 (graceful).
    # 길이 250자 한도. 자료에 없는 날짜 인용 차단.
    he = generated.get('history_evolution')
    if he is None or not isinstance(he, str):
        he = ''
    he = he.strip()
    if len(he) > 250:
        return f'FAIL_history_evolution_too_long:{len(he)}'
    if he and resources.get('history_changes'):
        # 허용 날짜를 YYYYMMDD 8자리로 통일
        allowed = set()
        for h in resources['history_changes']:
            d = re.sub(r'\D', '', str(h.get('공포일자', '')))[:8]
            if len(d) == 8:
                allowed.add(d)
        # he에서 날짜 형식 추출 (비제로패딩·한글 날짜·구분자 변형 모두 처리)
        cited_raw = re.findall(
            r'(\d{4})\s*[-./년]\s*(\d{1,2})\s*[-./월]\s*(\d{1,2})|\b(\d{8})\b', he)
        cited_norm = set()
        for tup in cited_raw:
            if tup[3]:
                cited_norm.add(tup[3])
            elif tup[0]:
                y, mo, d = tup[0], tup[1].zfill(2), tup[2].zfill(2)
                cited_norm.add(f"{y}{mo}{d}")
        # Codex 권장 2: he가 채워졌으면 최소 1개 날짜 인용 요구
        if not cited_norm:
            return 'FAIL_history_evolution_no_date'
        for c in cited_norm:
            if c not in allowed:
                return f'FAIL_history_evolution_uncited_date:{c}'
    elif he and not resources.get('history_changes'):
        # 연혁 변화 자료 없는데 history_evolution이 채워졌으면 의심 → 비우기
        he = ''
    generated['history_evolution'] = he

    return 'PASS'


def enrich_card(card, jo, jo_title, version, resources):
    if not GEMINI_API_KEY:
        card['llm_status'] = 'skip_no_api_key'
        return
    n_admin = len(resources['admin_cases'])
    n_court = len(resources['court_cases'])
    print(f"  🤖 제{jo}조 LLM 호출 (해설{'✓' if resources['law_comment'] else '✗'} · 행정심판 {n_admin} · 대법원 {n_court})")
    generated = generate_learning_content(jo, jo_title, version, resources)
    if not generated:
        card['llm_status'] = 'skip_call_failed'
        return
    if generated.get('status') != 'ok':
        card['llm_status'] = 'skip_llm_returned_skip'
        card['llm_note'] = generated.get('reason', '')
        return
    verdict = verify_content(generated, jo, resources)
    if verdict != 'PASS':
        card['llm_status'] = 'skip_verification_failed'
        card['llm_note'] = verdict
        card['llm_draft'] = generated
        print(f"    ❌ {verdict}")
        return
    print(f"    ✅ PASS")

    # PR-H5-δ → ε: 사후 검증 — 외부 키워드 누출 감지 + 자동 폴백 승격
    # 누출 감지 시 LLM 콘텐츠 신뢰도 X — 카드에 적용하지 않고 article 폴백 (조문 본문만 노출).
    # 잘못된 카드가 사용자에게 그대로 노출되는 위험 차단.
    _case_texts = [c.get('full_text', '') for c in
                   (resources.get('admin_cases') or []) + (resources.get('court_cases') or [])]
    leaked = detect_external_keywords(generated, resources.get('article_text') or '',
                                      extra_allowed_texts=_case_texts)
    if leaked:
        # 2026-10-18: 바로 기각하지 않고 금지 주제를 명시해 1회 재생성
        # (3.8-flash가 벌칙 조문에 타 조문 처벌 사유를 끌어오던 10/12 제156조 사례)
        print(f"    ⚠️ 외부 키워드 누출 감지: {leaked} — 금지 주제 명시 후 1회 재생성")
        retry = generate_learning_content(jo, jo_title, version, resources, ban_themes=leaked)
        retry_outcome = '재생성 호출 실패'
        if retry and retry.get('status') == 'ok':
            retry_outcome = '재생성 검증 실패'
            if verify_content(retry, jo, resources) == 'PASS':
                leaked2 = detect_external_keywords(retry, resources.get('article_text') or '',
                                                   extra_allowed_texts=_case_texts)
                retry_outcome = f'재생성 재누출: {leaked2}'
                if not leaked2:
                    generated = retry
                    leaked = []
                    print("    ✅ 재생성 통과 (누출 제거)")
    card['verification'] = {
        'external_keywords_leaked': leaked,
        'status': 'clean' if not leaked else 'external_keywords_detected',
    }
    if leaked:
        # 자동 폴백 — LLM 콘텐츠 미적용, llm_draft에 원본 보존(디버깅용)
        card['llm_status'] = 'skip_external_keywords_leaked'
        card['llm_note'] = f'leaked: {leaked} ({retry_outcome})'   # 재시도 실패 사유 보존 (Codex 상호검증)
        card['llm_draft'] = generated
        print(f"    ⚠️ 기각 — 최초 누출 {leaked}, {retry_outcome} → article 폴백 (LLM 콘텐츠 미적용)")
        return
    rc = generated.get('related_cases', [])
    # R12-D: case_analysis가 언급한 사건번호가 related_cases에 빠졌으면 보강 —
    # UI 전문 펼침이 related_cases 기준이라, 누락 시 인용 판례를 못 펼침.
    allowed = {c['case_no']: c
               for c in resources['admin_cases'] + resources['court_cases'] if c.get('case_no')}
    rc_nos = {c.get('case_no') for c in rc if isinstance(c, dict)}
    ca_text = generated.get('case_analysis', '')
    for cn, src in allowed.items():
        if cn in ca_text and cn not in rc_nos:
            rc.append({
                'case_no': cn,
                'type': src.get('type', ''),
                'title': src.get('title') or src.get('case_name', ''),
                'result': src.get('result', ''),
                'lesson': '',
            })
            rc_nos.add(cn)
    # R12-C: analysis_type은 코드가 확정 — 관련 판례 유무 기준 (LLM 값 신뢰 안 함)
    card['learning_content'] = {
        'oneliner': generated['oneliner'],
        'explanation': generated['explanation'],
        'source_article': generated['source_article'],
        'case_analysis': generated['case_analysis'],
        'teaching_application': generated['teaching_application'],
        'related_cases': rc,
        'analysis_type': 'case' if rc else 'commentary',
        'key_issues': generated.get('key_issues', []),
        'study_points': generated.get('study_points', []),
        'reference_digest': generated.get('reference_digest', []),  # R16
        'history_evolution': generated.get('history_evolution', ''),  # S7
    }
    card['llm_status'] = 'ok'


# ─── 카드/일일 빌드 ──────────────────────────────────────────────

def revision_after(jo, case_date, law_history):
    """jo 조문이 case_date 이후 실질 개정(시행)됐으면 가장 이른 개정 연도, 없으면 None (R9-3)."""
    cd = parse_date_tuple(case_date)
    if not cd:
        return None
    years = []
    for rev in law_history.get(jo, []):
        rd = parse_date_tuple(rev.get('시행일자'))
        if rd and rd > cd:
            years.append(rd[0])
    return min(years) if years else None


def inject_history_notes(card, jo, resources, law_history):
    """related_cases에 연혁 주의(history_note)를 코드가 결정론적으로 주입 (R9-3).
    판례 확정일 이후 조문이 실질 개정됐을 때만 표시 — 변경 없으면 표시하지 않는다."""
    lc = card.get('learning_content')
    if not lc:
        return
    case_dates = {c['case_no']: c.get('date', '')
                  for c in resources['admin_cases'] + resources['court_cases']}
    for rc in lc.get('related_cases', []):
        if not isinstance(rc, dict):
            continue
        yr = revision_after(jo, case_dates.get(rc.get('case_no', '')), law_history)
        rc['history_note'] = (
            f"이 판례는 {yr}년 개정 이전 사안 — 인용 조문이 그 뒤 개정되어 현행 적용 시 확인 필요"
            if yr else '')


def _case_relevance_score(jo, jo_title, case):
    """코드 관련성 점수 — '도로교통법 … 제N조' 인접 인용 +2, 조문 제목어 +1씩 (R9-5 fallback).
    R15-2: '도로교통법' 근접을 요구해 '헌법 제12조' 오인을 막고, 가지조문
    (제N조의M)과 부모조문(제N조)을 정확히 구분한다 (Codex 코드검증 반영)."""
    text = (case.get('case_name', '') + ' ' + case.get('title', '')
            + ' ' + (case.get('full_text', '') or '')[:600])
    sjo = str(jo)
    if '의' in sjo:
        main, sub = sjo.split('의', 1)
        jo_pat = rf'제\s*{main}\s*조의\s*{sub}'
    else:
        jo_pat = rf'제\s*{sjo}\s*조(?!의)'
    score = 2 if re.search(rf'도로교통법.{{0,20}}{jo_pat}', text) else 0
    for word in re.findall(r'[가-힣]{2,}', jo_title or ''):
        if word in text:
            score += 1
    return score


def filter_relevant_cases(jo, jo_title, resources):
    """관련성 사전 필터 (R9-5) — 조문 핵심 주제와 직접 관련된 판례만 남긴다.
    단일 과제 LLM 필터 + 실패·파싱오류 시 코드 점수 상위로 fallback (원 후보 전체 X)."""
    cases = resources['admin_cases'] + resources['court_cases']
    if len(cases) <= 1:
        return resources
    listing = []
    for c in cases:
        name = c.get('case_name') or c.get('title', '')
        listing.append(f"- {c['case_no']} | {name}\n  {(c.get('full_text', '') or '')[:300]}")
    # PR-H5-γ: 조문 원문(항·호 전문) 명시 + 옛 조문번호 인용 함정 안내
    # 도교법은 개정으로 처벌 조항이 이동 (예: 옛 제150조 제2호 → 현행 제148조의2 음주측정거부).
    # 판례가 옛 번호로 도교법 조문을 인용하면 매핑 인덱스가 잘못 분류할 수 있어, LLM에게
    # "판례의 핵심 쟁점이 현행 조문 본문에 등장하지 않는 처벌 사유면 제외"를 명시.
    article_text = resources.get('article_text') or ''
    prompt = (
        f"도로교통법 제{jo}조({jo_title})의 핵심 주제와 **직접 관련된** 판례만 골라라.\n"
        f"다른 조문 위반이 본질인 사건이거나 제{jo}조를 스쳐 언급한 정도면 제외한다.\n\n"
        "[중요 — 옛 조문번호 인용 함정]\n"
        "도교법은 개정으로 처벌 조항이 옮겨가는 경우가 있다. 판례가 옛 조문번호(과거 시점의\n"
        "도교법 제N조)를 인용했더라도, 그 판례의 **핵심 쟁점**(예: 음주측정거부, 무면허,\n"
        "사고미조치 등)이 **현행 [조문 원문]에 등장하지 않는 처벌 사유**라면 그 판례는 제외하라.\n"
        "예: 카드 조문 본문에 '음주측정거부'가 없는데 판례 핵심이 음주측정거부면 제외.\n\n"
        f"[조문 원문 — 항·호 전문]\n{article_text or '(본문 미제공)'}\n\n"
        f"[조문 해설 요지]\n{(resources.get('law_comment') or '')[:400]}\n\n"
        f"[후보 판례]\n" + '\n\n'.join(listing) +
        '\n\n[출력 — JSON만] {"relevant": ["사건번호", ...], "reason": "근거 한 줄"}'
    )
    resp = call_gemini_api(prompt, temperature=0.0)
    keep = None
    if resp:
        try:
            parsed = json.loads(_strip_codeblock(resp))
        except json.JSONDecodeError:
            parsed = None
        # 응답이 dict({"relevant":[...]})·list([...]) 둘 다 허용 (bare 배열 시 크래시 방지)
        rel = (parsed.get('relevant') if isinstance(parsed, dict)
               else parsed if isinstance(parsed, list) else None)
        if isinstance(rel, list):
            keep = {str(x).strip() for x in rel}
    if keep is None:  # LLM 실패·파싱오류 — strict fallback (R15-2, Codex 반영)
        # LLM 필터 실패 시 recall보다 precision 우선 — 코드 점수가 충분한(≥3:
        # 도교법 제N조 인접 인용 + 조문 제목어 1개 이상) 판례만 통과, 없으면 0건.
        def _strong(c):
            return _case_relevance_score(jo, jo_title, c) >= 3
        admin = sorted([c for c in resources['admin_cases'] if _strong(c)],
                       key=lambda c: -_case_relevance_score(jo, jo_title, c))[:MAX_ADMIN_CASES]
        court = sorted([c for c in resources['court_cases'] if _strong(c)],
                       key=lambda c: -_case_relevance_score(jo, jo_title, c))[:MAX_COURT_CASES]
        print(f"    ⚠️ 관련성 필터 실패 — strict fallback: {len(admin) + len(court)}건 통과")
        return {**resources, 'admin_cases': admin, 'court_cases': court}
    # 관련 판례 중 코드 점수 상위로 최종 카드 노출 수만큼만
    admin = sorted([c for c in resources['admin_cases'] if c['case_no'] in keep],
                   key=lambda c: -_case_relevance_score(jo, jo_title, c))[:MAX_ADMIN_CASES]
    court = sorted([c for c in resources['court_cases'] if c['case_no'] in keep],
                   key=lambda c: -_case_relevance_score(jo, jo_title, c))[:MAX_COURT_CASES]
    print(f"    🔎 관련성 필터: 후보 {len(cases)}건 → {len(admin) + len(court)}건")
    return {**resources, 'admin_cases': admin, 'court_cases': court}


def build_case_card(selection, indexes, target_date=None, use_llm=True):
    """Phase 2 2b-γ: 판례 카드 빌드. case_llm으로 6필드 학습 콘텐츠 생성.
    페어링된 article 조문 정보(jo, jo_title)를 같이 노출 — '하루 주제 통일'."""
    case = selection['case']
    paired_jo = selection['jo']
    paired_title = selection.get('jo_title', '')
    source = case['source']
    case_no = case['case_no']
    case_data = case['case_data']

    card = {
        'card_id': 'card-1',
        'rank': 1,
        'card_type': 'case',
        'selection_basis': selection['basis'],
        'paired_article': {
            '매핑법률조문': paired_jo,
            '매핑법률조문제목': paired_title,
            'viewer_link': f'../viewer.html?jo={paired_jo}',
            'article_text': indexes['law_articles'].get(paired_jo, ''),
        },
        'case_info': {
            'source': source,
            'case_no': case_no,
            'category': case.get('category'),
            'priority_matched': case.get('priority_matched', False),
            'court': case_data.get('court', ''),
            'date': case_data.get('date', ''),
            'case_name': case_data.get('case_name') or case_data.get('title', ''),
            'result': case_data.get('result', ''),
        },
        'case_full_text': (case_data.get('ruling') or case_data.get('reasoning') or ''),
    }

    if use_llm and GEMINI_API_KEY:
        print(f"  🤖 case 카드 LLM 호출 (제{paired_jo}조 페어링: {source} {case_no})", flush=True)
        # PR-H5-θ: paired_jo 본문을 LLM에 명시 전달 (페어링 미스매치 예방 — LLM이 본문과
        # 판례 핵심 쟁점 일치 여부를 자체 확인 후 미일치 시 status='skip' 응답)
        article_text = indexes['law_articles'].get(paired_jo, '')
        lc = generate_case_learning_content(case_data, source, paired_jo, paired_title,
                                             paired_article_text=article_text)
        if lc and not lc.get('_error'):
            # PR-H5-η: case 카드도 외부 키워드 누출 검증 — paired_jo의 조문 본문 기준
            # (LLM이 규칙 0번 위반해 응답한 경우의 사후 안전망)
            leaked = detect_external_keywords(lc, article_text,
                                              extra_allowed_texts=(card['case_full_text'],))
            card['verification'] = {
                'external_keywords_leaked': leaked,
                'status': 'clean' if not leaked else 'external_keywords_detected',
            }
            if leaked:
                # 페어링 미스매치 — 판례가 paired_jo와 무관한 다른 조문 사안. article 폴백 트리거.
                card['llm_status'] = 'skip_external_keywords_leaked'
                card['llm_note'] = f'leaked: {leaked}'
                card['llm_draft'] = lc
                print(f"    ⚠️ 외부 키워드 누출 감지: {leaked} → 페어링 미스매치 의심 (case 폴백 트리거)", flush=True)
            else:
                card['learning_content'] = lc
                card['llm_status'] = 'ok'
                print(f"    ✅ 6필드 생성 완료", flush=True)
        elif lc and lc.get('_error'):
            card['learning_content'] = lc  # _error 박힌 dict 그대로 — 폴백이 인식
            card['llm_status'] = 'ok'      # _error 분기는 호출자가 lc 확인
        else:
            card['llm_status'] = 'skip_call_failed'
    else:
        card['llm_status'] = 'skipped_by_flag' if not use_llm else 'skip_no_api_key'
    return card


# 한국도로교통공단 교통안전교육 교수 강의 컨텍스트 (사용자 결정 2026-05-26):
#   - 수강생: 면허정지·면허취소 받은 운전자 (여객운수종사자·화물운수종사자 포함)
#   - 핵심 법령: 도로교통법 + 교통사고처리 특례법
#   - 보조 법령(자관법·여객·화물·tkga·형소법): 운전자 의무·교통사고 처리 측면만.
#     사업자 면허·운임·등록·정비업 등 사업자 측 디테일은 생략 (교수는 그 깊이까지 알 필요 없음).
GROUP_TEACHING_CONTEXT = {
    'tlspc': (
        '교통사고처리 특례법 — **핵심 법령**. 한국도로교통공단 교통안전교육 교수 강의의 중심. '
        '공소권있는 사고가 어떻게 기소되어 처리되는지(12개 중대법규 위반·반의사불벌·종합보험 가입), '
        '교통사고 운전자에게 적용되는 형사처벌 특례 흐름을 충실히 풀어 설명.'
    ),
    'tkga': (
        '특정범죄 가중처벌법 — 보조 법령. 교통 관련 가중처벌만 강의 대상. '
        '도주차량(뺑소니)·위험운전치사상(음주약물)·어린이보호구역 사상(민식이법) 등이 '
        '일반 교통사고 처벌과 어떻게 다르게 가중되는지 풀어 설명. '
        '교통과 무관한 가중처벌은 다루지 않음.'
    ),
    'crim_proc': (
        '형사소송법 — 보조 법령. **교통사고 처리 절차**만 강의 맥락. '
        '일반 형사절차가 아니라 (예: 공소권있는 사고가 어떻게 기소되어 처리되는지, '
        '뺑소니 도주 운전자의 긴급체포·현행범 체포, 음주측정 거부 시 임의수사·체포, '
        '운전자에게 적용되는 진술거부권 고지, 보복운전 등 특수협박 처리, 반의사불벌 사고의 공소권)에서 '
        '이 조문이 어떻게 적용되는지 풀어 설명. 교통사고 처리 흐름 외 일반 형사절차 일반론은 최소화.'
    ),
    'car_mgmt': (
        '자동차관리법 — 보조 법령. **공단 교수는 이 법까지 디테일하게 알 필요 없음**. '
        '면허정지·취소 운전자 강의에서 운전자 책임과 직접 연결되는 부분만 짧게 풀이. '
        '차량등록·정비업 등록·등록사업자 규제 같은 사업자 측 디테일은 생략. '
        '운전자가 실제 알아야 할 자동차 안전관리 의무 정도만.'
    ),
    'passenger_transport': (
        '여객자동차 운수사업법 — 보조 법령. **공단 교수는 디테일하게 알 필요 없음**. '
        '교수는 면허정지·취소된 여객운수종사자(택시·버스 등)도 교육 대상으로 만남. '
        '강의는 **운전자 의무·운전자격·교통사고 시 적용**되는 핵심만 짧게 풀이. '
        '사업자 면허·운임·운수회사 규제 등 사업자 측 디테일은 생략.'
    ),
    'cargo_transport': (
        '화물자동차 운수사업법 — 보조 법령. **공단 교수는 디테일하게 알 필요 없음**. '
        '교수는 면허정지·취소된 화물운수종사자도 교육 대상으로 만남. '
        '강의는 **운전자 의무·종사자격·교통사고 시 적용**되는 핵심만 짧게 풀이. '
        '사업자 등록·운임·화물자동차 등록 등 사업자 측 디테일은 생략.'
    ),
}


def generate_other_group_article_content(group, jo, jo_title, article_text, label, cases=None):
    """Phase 3 PR-C — 다른 그룹 article 카드용 LLM 콘텐츠 (5필드).
    2026-05-29 보강: 사용자(공단 교수) 요구 — 조문 요약 + 참고할 내용·교육 시사점·공부 포인트.
    PR-G — 그룹별 강의 맥락(GROUP_TEACHING_CONTEXT) 추가. 교수 강의용 콘텐츠로 유도.
    출력 5필드: oneliner·explanation·key_issues(list)·teaching_application·study_points(list).
    품질 기준: key_issues·study_points 각 ≥2건이면 enhanced. 미달 시 ok_partial. 모두 비면 None.
    학습 콘텐츠 생성 실패 시 None 반환 → 호출자는 simple_other_group 폴백."""
    if not GEMINI_API_KEY:
        return None
    # Codex 권장 — 절단 발생 시 프롬프트에 명시 (제공된 범위 밖 추정 금지)
    BODY_LIMIT = 3000
    truncated = len(article_text) > BODY_LIMIT
    body = article_text[:BODY_LIMIT]
    trunc_note = (
        "\n[주의] 아래 본문은 앞부분 일부(절단됨)이므로 제공된 범위만 요약한다. 본문 끝에 단정 표현 자제.\n"
        if truncated else ""
    )
    teaching_ctx = GROUP_TEACHING_CONTEXT.get(group, '')
    teaching_block = f"\n[강의 맥락 — 이 조문이 학습 카드로 의미 있도록 풀어 설명]\n{teaching_ctx}\n" if teaching_ctx else ""

    # 2026-06-05: 관련 판례 발췌 — 있으면 case_analysis 작성용으로 프롬프트에 제공(이 발췌만 근거)
    cases_block = ""
    if cases:
        _lines = []
        for i, c in enumerate(cases, 1):
            _lines.append(
                f"■ 판례{i} [{c.get('case_no','')}] ({c.get('court','')} {c.get('date','')}) "
                f"죄명: {c.get('case_name','')}\n판결문 발췌: {(c.get('ruling') or '')[:1500]}"
            )
        cases_block = (
            "\n[관련 판례 — 아래 판결문 발췌만 근거로 사용. 여기 없는 사건번호·사실관계·결론·법리는 절대 추가 금지]\n"
            + "\n\n".join(_lines) + "\n"
        )

    prompt = f"""당신은 한국도로교통공단 교통안전교육 교수의 학습 콘텐츠 작성자입니다. 교수들이 매일 아침 읽고 강의에 활용하므로 정확성·강의 적용성이 최우선입니다.
{teaching_block}
[학습 대상]
{label} 제{jo}조 {jo_title}

[작성 규칙 — 위반 시 자료 신뢰도 훼손, 반드시 지킬 것]

A. 핵심 3필드 (oneliner·explanation·key_issues) — 본문 엄격 준수:
0. ★★★ 사실 정확성 절대 규칙 — 아래 [조문 본문] 섹션의 본문에 명시된 처벌 대상·행위 유형·키워드만 사용한다.
   본문에 없는 단어·개념(예: 음주측정거부, 무면허, 사고미조치 등 다른 조문에 속하는 처벌 사유)을 사전 학습 지식으로
   추측·연결해 끌어오는 것 절대 금지.
1. 아래 조문 본문에 명시된 내용만 사용한다. 본문에 없는 사례·통계·정책 평가는 절대 쓰지 않는다.
2. 법률 용어는 본문 표현을 그대로 쓴다. 일상어로 의역하지 않는다.
3. '항상'·'모든 경우'·'반드시'·'예외 없이' 같은 단정·일반화는 본문이 명확히 그렇게 규정할 때만. 불명확하면 유보적 표현.
4. 법령명·조문번호 외 외부 법령 관계를 본문이 명시하지 않은 한 추정하지 않는다.
4-1. ★ 교육적 표현(예: "운전자 책임", "사고 위험", "안전과 직결")을 쓰더라도 **본문에 명시된 주체·금지행위·요건을 벗어난 효과·위험·책임 평가는 핵심 3필드에 쓰지 않는다**. 그런 교육 통찰은 시사점 2필드(B)에서만 다룬다.

B. 시사점 2필드 (teaching_application·study_points) — 본문 범위 내 교육 통찰 허용:
5. 본문에서 확인되는 주체·행위·요건을 벗어나지 않는 범위에서 **교통안전교육·교통사고 처리 맥락의 교육 통찰**을 작성한다.
   본문 외 사례·통계는 끌어오지 말되, 본문이 다루는 영역의 강의 활용성·학습 의의는 풀어 설명한다.
6. 불명확하면 빈 list/문자열로 둔다. 추측보다 빈 채로 두는 게 낫다.

[출력 형식 — 순수 JSON 객체 1개. 마크다운 코드블럭 금지. 한국어]
{{
  "oneliner": "이 조문의 핵심을 한 줄(50~100자)로. 교통안전교육 적용 관점. 마침표로 끝.",
  "explanation": "이 조문이 무엇을 규정하고, 교통사고 처리·운전자 책임에 어떻게 연결되는지 본문 기반 풀이 (3~5문장).",
  "key_issues": [
    "본 조문이 다루는 핵심 쟁점 1 (40~120자, 본문 명시 내용만)",
    "핵심 쟁점 2 (40~120자)",
    "핵심 쟁점 3 (40~120자, 가능하면)"
  ],
  "teaching_application": "공단 교수가 강의에서 이 조문을 어떻게 풀어 설명할지 (120~220자, 1~2문장, 본문 범위 내 교육 시사점).",
  "study_points": [
    "교수·수강생이 이 조문에서 반드시 짚을 학습 포인트 1 (40~120자, '왜 이 부분을 공부해야 하는가' 관점)",
    "학습 포인트 2 (40~120자)",
    "학습 포인트 3 (40~120자, 가능하면)"
  ],
  "case_analysis": "위 [관련 판례] 섹션이 제공된 경우에만 작성. 제공된 판결문 발췌만 근거로, 각 판례의 사실관계·결론과 이 조문(제{jo}조)과의 연결을 사건별로 요약(사건당 200~400자, 사건 사이 빈 줄). 제공된 사건번호 외의 판례번호·사실·법리는 절대 인용·창작하지 말 것. 관련 판례 섹션이 없으면 빈 문자열 \"\"."
}}
{trunc_note}
[조문 본문]
{body}
{cases_block}
"""
    raw = call_gemini_api(prompt, temperature=0.2)
    if not raw:
        return None
    cleaned = re.sub(r'^```(?:json)?\s*|\s*```$', '', raw.strip(), flags=re.MULTILINE).strip()
    try:
        parsed = json.loads(cleaned)
    except (json.JSONDecodeError, TypeError):
        print(f"    ⚠️ JSON 파싱 실패", flush=True)
        return None
    if not isinstance(parsed, dict):
        print(f"    ⚠️ 응답이 dict 아님 ({type(parsed).__name__})", flush=True)
        return None
    # 필수 필드 — oneliner·explanation
    oneliner = parsed.get('oneliner', '')
    explanation = parsed.get('explanation', '')
    if not isinstance(oneliner, str) or not isinstance(explanation, str):
        print(f"    ⚠️ 필드 타입 오류 (oneliner·explanation 비-문자열)", flush=True)
        return None
    oneliner, explanation = oneliner.strip(), explanation.strip()
    if not oneliner or not explanation:
        print(f"    ⚠️ 빈 필드 (oneliner·explanation 비어 있음) — 보수적 회피 정상", flush=True)
        return None
    # 신규 3필드 정규화
    def _normalize_list(v, max_items=3):
        if not isinstance(v, list):
            return []
        out = []
        for item in v[:max_items]:
            if isinstance(item, str):
                s = item.strip()
                if s:
                    out.append(s)
        return out
    key_issues = _normalize_list(parsed.get('key_issues'))
    study_points = _normalize_list(parsed.get('study_points'))
    teaching = parsed.get('teaching_application', '')
    teaching = teaching.strip() if isinstance(teaching, str) else ''
    # 품질 판정 — key_issues·study_points 각 ≥3건이면 enhanced (프롬프트 가이드 충실). 미달 시 partial.
    # Codex 권장 — 임계 상향: 보강 배지의 신뢰성 확보 (2건은 가이드 미달)
    enhanced = len(key_issues) >= 3 and len(study_points) >= 3
    _ca = parsed.get('case_analysis', '')
    result = {
        'oneliner': oneliner,
        'explanation': explanation,
        'key_issues': key_issues,
        'study_points': study_points,
        'teaching_application': teaching,
        'case_analysis': _ca.strip() if isinstance(_ca, str) else '',
        '_quality': 'enhanced' if enhanced else 'partial',
    }
    return result


# 2026-06-05: 다른 그룹 카드에 사고 판례 결합 (사용자 요구 — 교특법 등이 조문 해설만 하던 문제)
# court_cases_data.json의 case_name에서 그 법령 판례를 식별하는 키워드.
# (car_mgmt·passenger_transport·cargo_transport는 court_cases_data에 사실상 없어 빈 결과→폴백)
OTHER_GROUP_CASE_KEYWORD = {
    'tlspc': '교통사고처리',
    'tkga': '특정범죄가중',
    'crim_proc': '형사소송',
}
# 조문 주제 키워드 — jo_title 토큰에 더해 관련성 점수를 보강 (조문↔판례 정합).
# 키워드 적은 조문(예: 벌칙)은 점수 미달 → 폴백(주제 불일치 판례 억지 결합 방지, Codex 권장).
OTHER_GROUP_JO_KEYWORDS = {
    'tlspc': {
        '3': ['처벌', '특례', '치상', '치사', '중과실', '신호', '중앙선', '횡단보도',
              '보행자', '제한속도', '앞지르기', '철길', '무면허', '음주', '보도', '인도', '어린이'],
        '4': ['종합보험', '공제', '공소', '보험', '가입'],
    },
}


def _case_analysis_cites_only(text, allowed):
    """case_analysis가 제공된 사건번호 외의 판례번호를 인용하지 않는지 검사 (환각 가드).
    사건번호는 'YYYY+사건부호+번호'(예: 2022노434, 2024헌마569) 형태 — 연도 접두(19/20xx)를
    요구해 '제27조제1항'·'제13조의2' 같은 조문 참조를 오탐하지 않는다. 'YYYY년'(날짜)은 제외.
    제공 집합 밖 사건번호가 하나라도 보이면 False → 호출자가 폴백."""
    for t in re.findall(r'(?:19|20)\d{2}[가-힣]{1,3}\d{1,6}', text or ''):
        m = re.match(r'(?:19|20)\d{2}([가-힣]{1,3})', t)
        if m and m.group(1) in ('년', '월', '일'):
            continue  # 날짜(예: 2026년6월) 오탐 제외
        if t not in allowed:
            return False
    return True


# 2026-06-09: 판례 회전 적용 그룹 (MVP: 교특법만 — 조문 적어 longevity 확보용). 금요일 회전 그룹은 추후.
ROTATE_CASE_GROUPS = {'tlspc', 'tkga'}   # 2026-10-10: 목요일 격주 편성으로 tkga도 판례 회전


def find_other_group_cases(group, jo, jo_title, indexes, max_cases=3, min_score=2, cursor=None):
    """다른 그룹(교특법 등) article 카드용 — court_cases_data.json에서 그 법령 + 조문 주제
    관련 판례를 선별한다. 환각 방지를 위해 '판례 목록은 코드가 소유'하고 LLM에는 해설만 맡긴다.
    관련 판례가 없으면 [](호출자가 기존 enhanced 폴백).
    cursor=None: 관련성(점수·길이) 상위 max_cases 고정 — 기존 동작(다른 그룹 호출 호환).
    cursor=int: 품질필터 통과 풀을 조문별 고정 시드로 셔플 후 cursor 윈도우 → 회전마다 다른 판례
                (교특법처럼 조문 적은 그룹 콘텐츠 longevity). 결정론적(시드·정렬 고정)."""
    kw = OTHER_GROUP_CASE_KEYWORD.get(group)
    if not kw:
        return []
    court_data = (indexes or {}).get('court_data') or {}
    if not court_data:
        return []
    topic = list(OTHER_GROUP_JO_KEYWORDS.get(group, {}).get(jo, []))
    topic += [t for t in re.split(r'[^가-힣]+', jo_title or '') if len(t) >= 2]
    if not topic:
        return []
    # 교통사고 도메인 게이트 — '사고 판례'만 결합(형사소송법 등의 절차 일반 판례 배제, Codex 권장)
    DOMAIN = ('교통', '도로', '운전', '차량', '자동차', '사고', '보행자', '음주', '횡단보도', '신호')
    scored = []
    for cid, c in court_data.items():
        name = c.get('case_name') or ''
        if kw not in name:
            continue
        ruling = c.get('ruling') or ''
        if len(ruling) < 100:
            continue
        hay = name + ' ' + ruling
        if not any(d in hay for d in DOMAIN):
            continue
        score = sum(1 for t in topic if t in hay)
        if score < min_score:
            continue
        scored.append((score, min(len(ruling), 4000), c))
    if not scored:
        return []

    def _pack(c):
        cno = (c.get('case_no') or '').strip().rstrip(',. ')  # 후행 쉼표·공백 정제 (인용 가드 정합)
        if not cno:
            return None
        return {
            'case_no': cno,
            'case_name': c.get('case_name', ''),
            'date': c.get('date', ''),
            'court': c.get('court', ''),
            'ruling': c.get('ruling', ''),
        }

    if cursor is None:
        # 기존 동작 — 관련성(점수·길이) 상위 고정. case_no tie-break로 결정론.
        scored.sort(key=lambda x: (-x[0], -x[1], (x[2].get('case_no') or '')))
        picks = [c for _, _, c in scored[:max_cases]]
    else:
        # 회전 — 품질 통과 풀을 case_no 기준 중복 제거 후, 조문별 해시값으로 결정론 정렬(셔플 효과,
        # Python 버전·dict 순회 순서 무관 영구 고정) → cursor 윈도우. 풀이 deduped라 윈도우가 항상 채워짐.
        def _cno(c):
            return (c.get('case_no') or '').strip().rstrip(',. ')
        uniq = {}
        for _, _, c in scored:
            k = _cno(c)
            if k and k not in uniq:
                uniq[k] = c
        pool = sorted(uniq.values(),
                      key=lambda c: hashlib.sha256(f'{group}:{jo}:{_cno(c)}'.encode()).hexdigest())
        n = len(pool)
        if n <= max_cases:
            picks = pool                       # 풀이 작으면 그대로
        else:
            start = (int(cursor) * max_cases) % n
            picks = [pool[(start + i) % n] for i in range(max_cases)]  # n>max·deduped — 서로 다른 사건

    out, seen = [], set()
    for c in picks:
        p = _pack(c)
        if p and p['case_no'] not in seen:
            seen.add(p['case_no'])
            out.append(p)
    return out


def build_other_group_article_card(selection, indexes=None, use_llm=True, target_date=None):
    """Phase 3 S5 PR-A: 다른 그룹 article 카드. 조문 본문 + 화이트리스트 메타.
    Phase 3 PR-C: use_llm=True면 간단 LLM 콘텐츠(oneliner + explanation) 추가.
    2026-06-05: 조문 주제 관련 판례가 있으면 case_analysis + related_cases 결합(full 카드).
    2026-06-09: 회전 그룹(교특법)은 target_date 주차 기반 cursor로 매 회전 다른 판례 (longevity)."""
    group = selection['group']
    jo = selection['jo']
    art = _load_other_group_article(group, jo) or {}
    label = _other_group_label(group)
    jo_title = art.get('조문제목', '')
    # 본문 텍스트 결합 — 항·호·목내용에는 이미 번호(①·1.·가.) 포함되어 있으므로 번호 prefix 생략
    parts = [art.get('조문내용', '')]
    for h in (art.get('항') or []):
        if h.get('항내용'):
            parts.append(h['항내용'])
        for ho in (h.get('호') or []):
            if ho.get('호내용'):
                parts.append('  ' + ho['호내용'])
            for mo in (ho.get('목') or []):   # 목 순회 — Codex 권장
                if mo.get('목내용'):
                    parts.append('    ' + mo['목내용'])
    article_text = '\n'.join(p for p in parts if p.strip())

    card = {
        'card_id': 'card-1',
        'rank': 1,
        'card_type': 'article',
        'group': group,
        # Phase 3 PR-D — content_tier로 도교법 6필드 풀 카드와 다른 그룹 단순 2필드 카드 구분.
        # llm_status='ok'가 두 케이스를 섞지 않도록 명시 표지 (Codex PR-C 권장).
        'content_tier': 'simple',
        'selection_basis': selection.get('basis', {}),
        'law_info': {
            '법령유형': '법률',
            '법령명': label,
            '매핑법률조문': jo,
            '매핑법률조문제목': jo_title,
            'is_recent_revision': False,
            'categories': [label],
            'viewer_link': f'../viewer_{group}.html?jo={jo}' if group != 'road' else f'../viewer.html?jo={jo}',
            'article_text': article_text,
            'resources_found': {
                'has_law_comment': False,
                'admin_cases_count': 0,
                'court_cases_count': 0,
                'candidates_before_filter': 0,
            },
        },
        'llm_status': 'simple_other_group',
    }

    # PR-F: 조문 연혁(history_evolution) 추가 — article_history_{group}.json 활용
    history = _extract_jo_history(group, jo, max_changes=3)
    if history:
        card['history_evolution'] = history

    # 2026-06-05: 조문 주제 관련 판례 선별 (코드가 목록 소유 — 환각 방지)
    # 2026-06-09: 회전 그룹(교특법)은 발송 주차 기반 cursor로 매 회전 다른 판례 (longevity)
    cases = []
    if use_llm and GEMINI_API_KEY and article_text and indexes is not None:
        cursor = None
        if group in ROTATE_CASE_GROUPS and target_date:
            try:
                td = datetime.strptime(target_date, '%Y%m%d') if isinstance(target_date, str) else target_date
                cursor = (td - EPOCH).days // 7
            except (ValueError, TypeError):
                print(f"  ⚠️ target_date 파싱 실패({target_date!r}) — 판례 회전 미적용(상위 고정)", flush=True)
                cursor = None
        cases = find_other_group_cases(group, jo, jo_title, indexes, cursor=cursor)

    # 5필드 LLM 콘텐츠 + (판례 있으면) case_analysis. 판례 결합 성공 시 full 카드.
    if use_llm and GEMINI_API_KEY and article_text:
        print(f"  🤖 {label} 제{jo}조 LLM 호출"
              + (f" — 관련 판례 {len(cases)}건 결합" if cases else " — 5필드"), flush=True)
        lc = generate_other_group_article_content(group, jo, jo_title, article_text, label, cases=cases)
        if lc:
            quality = lc.pop('_quality', 'partial')  # 메타는 카드에 저장 X
            ca = (lc.get('case_analysis') or '').strip()
            allowed = {c['case_no'] for c in cases}
            # 판례 경로: case_analysis가 충실하고 제공된 사건번호만 인용 → full 카드(뷰어가 판례 섹션 렌더)
            if cases and len(ca) >= 80 and _case_analysis_cites_only(ca, allowed):
                lc['source_article'] = f'{label} 제{jo}조'
                lc['analysis_type'] = 'case'
                # related_cases·related_cases_full은 LLM이 아니라 코드가 구성 (환각 방지, Codex 권장)
                lc['related_cases'] = [{
                    'case_no': c['case_no'], 'type': 'court',
                    'title': c.get('case_name', ''), 'result': '', 'lesson': '',
                } for c in cases]
                card['related_cases_full'] = [{
                    'type': 'court', 'case_no': c['case_no'],
                    'title': c.get('case_name', ''), 'date': c.get('date', ''),
                    'court': c.get('court', ''), 'result': '',
                    'full_text': c.get('ruling', ''),
                } for c in cases]
                card['learning_content'] = lc
                card['content_tier'] = 'full'
                card['llm_status'] = 'ok'
                card['law_info']['resources_found']['court_cases_count'] = len(cases)
                print(f"    ✅ 판례 결합 full ({len(cases)}건 · case_analysis {len(ca)}자)", flush=True)
            else:
                # 판례 없음/부적합 → 기존 5필드 enhanced/partial 경로 (조문 해설만)
                lc.pop('case_analysis', None)
                card['learning_content'] = lc
                if cases and ca:
                    print(f"    ⚠️ 판례 case_analysis 검증 실패 — 조문 해설로 폴백", flush=True)
                if quality == 'enhanced':
                    card['content_tier'] = 'other_group_enhanced'
                    card['llm_status'] = 'ok'
                    print(f"    ✅ enhanced (key_issues {len(lc['key_issues'])}·study_points {len(lc['study_points'])})", flush=True)
                else:
                    card['llm_status'] = 'ok_partial'
                    print(f"    ⚠️ partial (시사점 부족)", flush=True)
        else:
            print(f"    ⚠️ LLM 실패 — simple_other_group 폴백 유지", flush=True)

    return card


def generate_sub_laws_content(leader_jo, leader_title, leader_text, subs):
    """화요일 하위법령 카드 LLM 콘텐츠 (full 카드와 같은 5필드 스키마 — 뷰어 호환).
    법률(의무·금지) ↔ 시행령(요건) ↔ 시행규칙(절차·기준·수치) 역할 구분 해설."""
    if not GEMINI_API_KEY:
        return None
    sub_blocks = []
    for s in subs:
        head = f"■ {s['법령유형']} 제{s['조키']}조 {s.get('조문제목', '')}"
        if s.get('role'):
            head += f" (역할: {s['role']})"
        sub_blocks.append(head + '\n' + s['본문'][:2200])
    prompt = f"""당신은 한국도로교통공단 교통안전교육 교수의 학습 콘텐츠 작성자입니다. 오늘 카드의 목적은 **법률 조문이 시행령·시행규칙에서 어떻게 구체화되는지**를 교수가 강의에 바로 쓸 수 있게 정리하는 것입니다.

[작성 규칙 — 반드시 지킬 것]
0. ★★★ 아래 제공된 조문 본문들에 명시된 내용만 사용한다. 본문에 없는 수치·기준·사례·다른 조문의 처벌 사유를 사전 지식으로 끌어오는 것 절대 금지.
1. 법률=의무·금지의 뼈대 / 시행령=요건·예외의 구체화 / 시행규칙=절차·서식·수치·처분기준 — 이 역할 구분이 드러나게 설명한다.
2. 법률 용어는 본문 표현 그대로. 불명확하면 유보적 표현 또는 빈 값.

[출력 형식 — 순수 JSON 객체 1개. 마크다운 코드블럭 금지. 한국어]
{{
  "oneliner": "법률 제{leader_jo}조가 하위법령에서 어떻게 구체화되는지 한 줄(50~100자). 마침표로 끝.",
  "explanation": "법률 조문의 뼈대 → 각 하위조문이 무엇을 구체화하는지 연결해 풀이 (4~6문장, 본문 기반).",
  "key_issues": ["법률-하위법령 연결의 핵심 쟁점 1 (40~120자, 본문 명시 내용만)", "쟁점 2", "쟁점 3 (가능하면)"],
  "teaching_application": "교수가 강의에서 '법에는 이렇게, 시행규칙에는 이렇게'를 어떻게 풀어 설명할지 (120~220자).",
  "study_points": ["하위법령에서 반드시 짚을 학습 포인트 1 (40~120자, 절차·기준·수치 중심)", "포인트 2", "포인트 3 (가능하면)"]
}}

[법률 조문 — 도로교통법 제{leader_jo}조 {leader_title}]
{leader_text[:2500]}

[위임 하위법령 조문들]
{chr(10).join(sub_blocks)}
"""
    raw = call_gemini_api(prompt, temperature=0.2)
    if not raw:
        return None
    cleaned = re.sub(r'^```(?:json)?\s*|\s*```$', '', raw.strip(), flags=re.MULTILINE).strip()
    try:
        parsed = json.loads(cleaned)
    except (json.JSONDecodeError, TypeError):
        print(f"    ⚠️ 하위법령 카드 JSON 파싱 실패", flush=True)
        return None
    if not isinstance(parsed, dict):
        return None
    oneliner = parsed.get('oneliner', '')
    explanation = parsed.get('explanation', '')
    if not (isinstance(oneliner, str) and oneliner.strip()
            and isinstance(explanation, str) and explanation.strip()):
        print(f"    ⚠️ 하위법령 카드 핵심 필드 빈 응답", flush=True)
        return None

    def _nlist(v, max_items=3):
        return [s.strip() for s in v[:max_items]
                if isinstance(s, str) and s.strip()] if isinstance(v, list) else []

    teaching = parsed.get('teaching_application', '')
    return {
        'oneliner': oneliner.strip(),
        'explanation': explanation.strip(),
        'key_issues': _nlist(parsed.get('key_issues')),
        'study_points': _nlist(parsed.get('study_points')),
        'teaching_application': teaching.strip() if isinstance(teaching, str) else '',
        'analysis_type': 'sub_laws',
    }


def build_sub_laws_card(selection, indexes, target_date=None, use_llm=True):
    """2026-10-10 편성 v2 — 화요일 하위법령 카드: 법률 리더 조문 + 위임 시행령·규칙 묶음."""
    leader_jo = selection['jo']
    jo_entry = indexes['law'].get(leader_jo)
    leader_title = jo_entry.get('title', '') if isinstance(jo_entry, dict) else ''
    leader_text = (indexes['law_articles'].get(leader_jo, '')
                   or _article_body_text(_road_article_entry('법률', leader_jo)))
    subs = selection['subs']
    card = {
        'card_id': 'card-1',
        'rank': 1,
        'card_type': 'sub_laws',
        'group': 'road',
        'content_tier': 'full',
        'selection_basis': selection['basis'],
        'law_info': {
            '법령유형': '하위법령',
            '법령명': '도로교통법',
            '매핑법률조문': leader_jo,
            '매핑법률조문제목': leader_title,
            'is_recent_revision': False,
            'categories': [selection['basis'].get('category') or '하위법령 학습'],
            'viewer_link': f'../viewer.html?jo={leader_jo}',
            'article_text': leader_text,
            'resources_found': {'has_law_comment': False, 'admin_cases_count': 0,
                                'court_cases_count': 0, 'candidates_before_filter': 0},
        },
        'sub_articles': [{k: s.get(k, '') for k in ('법령유형', '조키', '조문제목', 'role', '본문')}
                         for s in subs],
    }
    if selection.get('topic_id'):
        card['topic_id'] = selection['topic_id']
    if not use_llm:
        card['llm_status'] = 'skipped_by_flag'
        return card
    if not GEMINI_API_KEY:
        card['llm_status'] = 'skip_no_api_key'
        return card
    print(f"  🤖 하위법령 카드 LLM 호출 — 법 제{leader_jo}조 + 하위조문 {len(subs)}개", flush=True)
    lc = generate_sub_laws_content(leader_jo, leader_title, leader_text, subs)
    if not lc:
        card['llm_status'] = 'skip_call_failed'
        return card
    allowed_texts = [s['본문'] for s in subs]
    leaked = detect_external_keywords(lc, leader_text or ' ', extra_allowed_texts=allowed_texts)
    card['verification'] = {'external_keywords_leaked': leaked,
                            'status': 'clean' if not leaked else 'external_keywords_detected'}
    if leaked:
        card['llm_status'] = 'skip_external_keywords_leaked'
        card['llm_note'] = f'leaked: {leaked}'
        card['llm_draft'] = lc
        print(f"    ⚠️ 외부 키워드 누출: {leaked} — 발행 보류", flush=True)
        return card
    lc['source_article'] = f'도로교통법 제{leader_jo}조의 하위법령 (시행령·시행규칙)'
    card['learning_content'] = lc
    card['llm_status'] = 'ok'
    print(f"    ✅ 하위법령 카드 생성 완료", flush=True)
    return card


def build_card(selection, indexes, target_date=None, use_llm=True):
    # Phase 2 2b-γ: card_type 분기. case 카드는 별도 빌드.
    if selection.get('card_type') == 'case':
        return build_case_card(selection, indexes, target_date, use_llm)
    # 2026-10-10 편성 v2 — 화요일 하위법령 묶음 카드
    if selection.get('card_type') == 'sub_laws':
        return build_sub_laws_card(selection, indexes, target_date, use_llm)
    # Phase 3 S5 PR-A: 다른 그룹 article은 단순 카드 + PR-C LLM 콘텐츠
    if selection.get('group') and selection['group'] != 'road':
        return build_other_group_article_card(selection, indexes, use_llm=use_llm, target_date=target_date)

    jo = selection['jo']
    jo_entry = indexes['law'].get(jo)
    jo_title = jo_entry.get('title', '') if isinstance(jo_entry, dict) else ''

    version, changed = find_recent_revision(jo, indexes['revisions'], target_date)
    resources = find_resources(jo, indexes, selection['basis'].get('category'), jo_title)

    # R9-5: 관련성 사전 필터 — 조문과 직접 관련된 판례만 남김
    orig_count = len(resources['admin_cases']) + len(resources['court_cases'])
    if use_llm and GEMINI_API_KEY:
        resources = filter_relevant_cases(jo, jo_title, resources)

    card = {
        'card_id': 'card-1',
        'rank': 1,
        # PR-H7-fix: 카드 메타 필드 누락 보강 — selection에서 박힌 card_type/group을 card에 전달
        # (build_case_card·build_other_group_article_card는 박는데 도교법 article 빌더만 누락)
        # content_tier='full'은 명시성을 위한 추가 — viewer는 simple/full 구분으로 분기
        'card_type': selection.get('card_type', 'article'),
        'group': selection.get('group', 'road'),
        'content_tier': 'full',
        'selection_basis': selection['basis'],
        'law_info': {
            # 출처 라벨 명시 — 뷰어가 recent_revision.법령유형(개정된 '하위법령'의 유형)을
            # 카드 출처로 오표시하던 버그의 근본 차단 (2026-10-10 교차검증)
            '법령유형': '법률',
            '법령명': '도로교통법',
            '매핑법률조문': jo,
            '매핑법률조문제목': jo_title,
            'is_recent_revision': _is_recent_revision(version, changed, target_date),
            'categories': selection['info'].get('categories', []),
            'viewer_link': f'../viewer.html?jo={jo}',
            'article_text': indexes['law_articles'].get(jo, ''),  # 현행 조문 원문 (R8 D1)
            'resources_found': {
                'has_law_comment': resources['law_comment'] is not None,
                'admin_cases_count': len(resources['admin_cases']),
                'court_cases_count': len(resources['court_cases']),
                'candidates_before_filter': orig_count,
            },
        },
    }
    if version:
        # F1 권장 2: 조문시행일자 우선 (부칙별도시행일 케이스 정확화)
        effective_date = (changed.get('조문시행일자') if changed else None) or version.get('시행일자')
        card['law_info']['recent_revision'] = {
            '법령유형': version.get('법령유형'),
            '법령명': version.get('법령명'),
            '공포일자': version.get('공포일자'),
            '시행일자': effective_date,
            '버전시행일자': version.get('시행일자'),   # 참조용
            '제개정구분': version.get('제개정구분'),
            '제개정이유_원본': version.get('제개정이유', '').strip(),
        }

    # UI 전문 펼침용 (행정심판 + 대법원 통합)
    card['related_cases_full'] = [
        {
            'type': c['type'],
            'case_no': c['case_no'],
            'title': c.get('title') or c.get('case_name', ''),
            'date': c.get('date', ''),
            'court': c.get('court', ''),
            'result': c.get('result', ''),
            'full_text': c['full_text'],
        }
        for c in (resources['admin_cases'] + resources['court_cases'])
    ]

    # R5.5/R7-4: 자료 출처 가시화 — 해설집·실무자료 전문을 카드에 기록.
    # UI는 미리보기 + 접기/펼치기로 전체 노출. 길이는 인덱스 단계에서 이미 한정됨.
    card['source_materials'] = {
        'law_comment': resources['law_comment'] or None,
        'topic_docs': [
            {
                'doc_id': t.get('doc_id', ''),
                'title': t.get('title', ''),
                'excerpt': t.get('content', '') or '',
            }
            for t in resources.get('topic_docs', [])
        ],
    }

    if use_llm:
        enrich_card(card, jo, jo_title, version, resources)
        if card.get('llm_status') == 'ok':
            inject_history_notes(card, jo, resources, indexes['law_history'])
    else:
        card['llm_status'] = 'skipped_by_flag'

    return card


def _case_summary(case):
    """폴백 메타에 남길 case 요약(공개정보만)."""
    return {
        'source': case.get('source'),
        'case_no': case.get('case_no'),
    }


def _build_article_fallback(jo, indexes, target_date, use_llm, fallback_meta,
                             schedule):
    """case 카드 폴백 — 같은 jo로 article 카드를 빌드하고 fallback_meta 첨부.
    articles에 jo 없으면 None. schedule[key]도 article 폴백 사실에 맞춰 갱신."""
    articles = indexes['articles']
    if jo not in articles:
        return None
    sel = _make_article_selection(jo, articles)
    sel['basis']['fallback_from_case'] = fallback_meta
    print(f"  ↩️ article 폴백 — 제{jo}조 ({fallback_meta.get('reason')})")
    card = build_card(sel, indexes,
                      target_date=target_date.strftime('%Y%m%d'),
                      use_llm=use_llm)
    # schedule 갱신: 다음 빌드가 같은 실패를 반복하지 않게, 또 14일 중복회피 이력이
    # 실제 노출된 사건이 아니라 실패한 사건을 가리키지 않도록 article 형식으로 박음
    key = target_date.strftime('%Y-%m-%d')
    schedule[key] = {
        'type': 'article',
        'article': jo,
        'fallback_from_case': fallback_meta,
    }
    return card


def _build_case_card_with_fallback(selection, indexes, target_date, use_llm,
                                    schedule):
    """case 카드 빌드 + 빈 필드/호출 실패 시 1회 재페어링 또는 article 폴백.
    반환값은 항상 카드 dict (실패 시 첫 카드를 그대로 반환해 데이터 손실 방지).
    schedule[key]도 최종 결정(첫 사건 채택/재페어링 사건 채택/article 폴백)에 맞춰 갱신."""
    target_date_str = target_date.strftime('%Y%m%d')
    schedule_key = target_date.strftime('%Y-%m-%d')
    first_card = build_card(selection, indexes,
                            target_date=target_date_str, use_llm=use_llm)
    first_case = selection['case']
    first_status = first_card.get('llm_status')

    # use_llm=False면 article 폴백해도 동일하게 비어 있음 → 폴백 의미 없음
    if first_status == 'skipped_by_flag':
        return first_card

    # 1) LLM 호출 자체 실패·외부 키워드 누출 → 즉시 article 폴백
    # PR-H5-η: skip_external_keywords_leaked도 article 폴백 트리거 (페어링 미스매치 의심)
    if first_status in ('skip_call_failed', 'skip_no_api_key', 'skip_external_keywords_leaked'):
        reason_map = {
            'skip_call_failed': 'llm_call_failed',
            'skip_no_api_key': 'no_api_key',
            'skip_external_keywords_leaked': 'external_keywords_leaked',
        }
        reason = reason_map[first_status]
        meta = {'reason': reason, 'first_case': _case_summary(first_case),
                'retry_case': None}
        if first_status == 'skip_external_keywords_leaked':
            meta['leaked_themes'] = first_card.get('llm_note', '')
        return _build_article_fallback(selection['jo'], indexes, target_date,
                                        use_llm, meta, schedule) or first_card

    lc = first_card.get('learning_content')

    # 2) JSON 파싱 실패 → 즉시 article 폴백 (같은 프롬프트 재호출 무의미)
    if isinstance(lc, dict) and '_error' in lc:
        meta = {'reason': 'parse_failed', 'first_case': _case_summary(first_case),
                'retry_case': None}
        return _build_article_fallback(selection['jo'], indexes, target_date,
                                        use_llm, meta, schedule) or first_card

    # 3) 정상 응답 + 필드 충분 → 채택 (schedule entry는 이미 첫 사건 기준으로 박혀 있어 정확)
    if is_usable_case_learning_content(lc):
        return first_card

    # 4) 정상 응답이나 빈 필드 과다 → 재페어링 1회
    first_empty = count_empty_required_fields(lc)
    print(f"  🔁 case 카드 빈 필드 감지 ({first_empty}/{len(REQUIRED_KEYS)}) — 다른 사건으로 재페어링")

    exclude = [(first_case.get('source'), first_case.get('case_no'))]
    retry_selection = _try_case_selection(
        target_date, indexes['articles'], schedule, indexes,
        WEIGHT_POOL_SIZE, exclude_case_keys=exclude)

    if not retry_selection:
        meta = {
            'reason': 'no_retry_candidate',
            'first_case': {**_case_summary(first_case), 'empty_count': first_empty},
            'retry_case': None,
        }
        return _build_article_fallback(selection['jo'], indexes, target_date,
                                        use_llm, meta, schedule) or first_card

    retry_case = retry_selection['case']
    print(f"  🤖 재페어링 → {retry_case['source']} {retry_case['case_no']}")
    retry_card = build_card(retry_selection, indexes,
                            target_date=target_date_str, use_llm=use_llm)
    retry_lc = retry_card.get('learning_content')
    retry_status = retry_card.get('llm_status')

    # 5) 재페어링 카드도 못 쓰면 article 폴백
    if not is_usable_case_learning_content(retry_lc):
        if retry_status in ('skip_call_failed', 'skip_no_api_key'):
            reason = 'retry_llm_failed'
        elif isinstance(retry_lc, dict) and '_error' in retry_lc:
            reason = 'retry_parse_failed'
        else:
            reason = 'retry_also_empty'
        retry_empty = count_empty_required_fields(retry_lc)
        meta = {
            'reason': reason,
            'first_case': {**_case_summary(first_case), 'empty_count': first_empty},
            'retry_case': {**_case_summary(retry_case), 'empty_count': retry_empty},
        }
        return _build_article_fallback(selection['jo'], indexes, target_date,
                                        use_llm, meta, schedule) or retry_card

    # 6) 재페어링 성공 → ok_re_paired. schedule의 source/case_no를 retry 사건으로 갱신
    retry_card['llm_status'] = 'ok_re_paired'
    retry_card.setdefault('selection_basis', {})['re_paired_from'] = {
        **_case_summary(first_case), 'empty_count': first_empty,
    }
    if isinstance(schedule.get(schedule_key), dict):
        schedule[schedule_key]['source'] = retry_case.get('source')
        schedule[schedule_key]['case_no'] = retry_case.get('case_no')
        schedule[schedule_key]['re_paired_from'] = _case_summary(first_case)
    return retry_card


# (2026-10-10) 기존 source_only 폴백 주입(_ensure_renderable_card)은 제거됨 —
# 사용자 결정 "AI 해설 없으면 발행 금지"에 따라 발행 게이트(PUBLISH_OK_STATUSES)로 대체.
# 뷰어의 source_only 렌더 분기는 과거 저장 카드 호환을 위해 유지.


# 재생성 불필요한 '확정' 카드 상태 — 이중 트리거(GitHub cron + Vercel cron)의 두 번째
# 실행이 성공 카드를 덮어쓰지 않게 (운영 98일 중 61일 이중 생성 — 2026-10-10 교차검증).
# source_only·skip_*·simple_other_group은 여기 없음 → 다음 실행에서 자동 재시도.
FINAL_CARD_STATUSES = ('ok', 'ok_re_paired', 'ok_partial')

# 발행 허용 상태 — 2026-10-10 사용자 결정: "AI 해설이 없으면 학습카드는 발행 자체를
# 하지 않는다". 실패 시 저장·알림 모두 생략 → 같은 날 다음 트리거가 재시도.
# (기존 source_only '조문 원문 폴백 발행' 정책을 대체)
PUBLISH_OK_STATUSES = FINAL_CARD_STATUSES


def _schedule_needs_retry(schedule, target_date):
    """그 날짜 schedule이 '원래 슬롯(case/sub_laws) 실패 → article 폴백' 표식을 갖는지.
    True면 daily가 성공 article 카드여도 재생성해 원래 슬롯을 재시도한다
    (멱등 스킵이 복구를 영구히 막는 것 방지 — 2026-10-10 Codex 코드리뷰 치명 지적)."""
    entry = schedule.get(target_date.strftime('%Y-%m-%d'))
    return isinstance(entry, dict) and bool(
        entry.get('fallback_from_case') or entry.get('fallback_from_sub_laws'))


def _is_final_daily(doc):
    """저장된 daily JSON이 재생성 불필요한 성공본인지. 손상·실패·폴백이면 False(재생성)."""
    if not isinstance(doc, dict):
        return False
    if doc.get('status') == 'weekend':
        return True
    if doc.get('status') != 'ok':
        return False
    cards = doc.get('cards') or []
    if len(cards) != 1 or not isinstance(cards[0], dict):
        return False
    card = cards[0]
    if card.get('content_tier') == 'source_only':
        return False
    return card.get('llm_status') in FINAL_CARD_STATUSES


def build_daily(target_date, indexes, schedule, use_llm=True):
    base = {
        'date': target_date.strftime('%Y-%m-%d'),
        'generated_at': datetime.now().isoformat(),
        'milestone': 'M2.6',
        'version': 6,
    }
    # A4: 주말(토·일)은 카드 생성 안 함 — 주말엔 휴식
    if target_date.weekday() >= 5:
        base['status'] = 'weekend'
        return base
    if not indexes['articles']:
        base['status'] = 'skip'
        base['reason'] = 'index_articles.json 없음'
        return base

    selection = select_card_for_date(indexes['articles'], target_date, schedule, indexes=indexes)
    if not selection:
        base['status'] = 'skip'
        base['reason'] = '선정 후보 없음'
        return base

    b = selection['basis']
    card_type = selection.get('card_type', 'article')
    if card_type == 'case':
        ci = selection['case']
        print(f"\n📅 {target_date.strftime('%Y-%m-%d')} → 판례 카드 (제{selection['jo']}조 페어링) "
              f"| {ci['source']} {ci['case_no']} | priority_matched={ci.get('priority_matched')}")
        card = _build_case_card_with_fallback(selection, indexes, target_date,
                                               use_llm, schedule)
    else:
        print(f"\n📅 {target_date.strftime('%Y-%m-%d')} → 제{selection['jo']}조 "
              f"(w={b['weight_score']:.3f}, {b['category']}, "
              f"행정심판 {b['admin_case_count']}·대법원 {b['court_case_count']})")
        card = build_card(selection, indexes,
                          target_date=target_date.strftime('%Y%m%d'),
                          use_llm=use_llm)

    base['status'] = 'ok'
    base['cards'] = [card]
    # Phase 6: 금요일에 학습 원칙 카드 1장 추가 (cards는 1개 유지 — 호환성)
    if target_date.weekday() == 4:
        principle = _pick_principle_for_friday(target_date)
        if principle:
            base['daily_principle'] = principle
    return base


def main():
    sys.stdout.reconfigure(encoding='utf-8')
    parser = argparse.ArgumentParser(description='일일 학습 카드 생성 (M2.6 R3)')
    parser.add_argument('--date', type=str, default=None, help='시작 날짜 YYYY-MM-DD')
    parser.add_argument('--days', type=int, default=1, help='며칠치 생성 (기본 1)')
    parser.add_argument('--dry-run', action='store_true')
    parser.add_argument('--no-llm', action='store_true')
    parser.add_argument('--force', action='store_true',
                        help='이미 성공한 카드도 재생성 (manual:true 카드는 여전히 보호)')
    parser.add_argument('--time-budget', type=int, default=None, metavar='SEC',
                        help='실행 전체 시간 예산(초). 초과 시 남은 날짜·재시도를 포기하고 정상 종료 '
                             '(GitHub job 강제 취소 방지). 기본 무제한')
    args = parser.parse_args()
    global _DEADLINE
    if args.time_budget is not None:
        if args.time_budget <= 0:
            parser.error('--time-budget은 양수(초)여야 합니다')
        _DEADLINE = time.monotonic() + args.time_budget

    if args.date:
        try:
            start_date = datetime.strptime(args.date, '%Y-%m-%d')
        except ValueError:
            print(f"❌ --date 형식 오류: '{args.date}'")
            sys.exit(1)
    else:
        start_date = datetime.now()

    print("=" * 60)
    print(f"  📚 일일 학습 카드 생성 (M2.6 R3) — {start_date.strftime('%Y-%m-%d')} 부터 {args.days}일치")
    print("=" * 60)

    # Phase 6 가드: principles.json 정적 검증 — 환각 콘텐츠 운영 차단
    if VALIDATE_SCRIPT.exists():
        print("🔐 principles.json 검증 중...")
        _r = subprocess.run([sys.executable, str(VALIDATE_SCRIPT)],
                            capture_output=True, text=True, encoding='utf-8')
        if _r.stdout:
            print(_r.stdout.strip())
        if _r.returncode != 0:
            if _r.stderr:
                print(_r.stderr.strip())
            print("❌ principles.json 검증 실패 — 빌드 중단")
            sys.exit(1)

    # 화이트리스트-현행 조문 동기화 가드 (2026-10-10 Codex 감사 반영)
    _wl_errors = _validate_scheduled_whitelists()
    if _wl_errors:
        print("❌ 화이트리스트가 현행 조문과 불일치 — 빌드 중단 (법 개정 동기화 필요):")
        for _e in _wl_errors:
            print("   " + _e)
        sys.exit(1)
    if args.no_llm:
        print("⏭️ --no-llm")
    elif GEMINI_API_KEY:
        print(f"🔑 GEMINI_API_KEY 감지 (model={GEMINI_MODEL})")
    else:
        print("⚠️ GEMINI_API_KEY 없음")

    indexes = load_indexes()
    schedule = load_schedule()
    print(f"📚 인덱스: 해설 {len(indexes['law'])} · 행정심판 {len(indexes['cases'])} · "
          f"대법원 {len(indexes['court_index'])} · 후보풀 {len(indexes['articles'])}")

    OUTPUT_DIR.mkdir(exist_ok=True)
    # 카드 간 간격 (분당 한도 429 회피) — 실제 카드 생성 사이에만 대기. --no-llm은 대기 없음.
    gap = 25 if (args.days > 1 and not args.no_llm) else 0
    results = []
    last_was_card = False
    for d in range(args.days):
        target = start_date + timedelta(days=d)
        _remaining = _remaining_budget()
        _need = 30 + (gap if last_was_card else 0)   # 카드 간 대기(gap)까지 예산에 포함
        if d > 0 and _remaining is not None and _remaining < _need:
            print(f"  ⏱️ 시간 예산 소진 — {target.strftime('%Y-%m-%d')}부터는 다음 실행에서 처리")
            break
        # 수동 지정 카드 보호 — daily_<date>.json에 manual:true가 있으면 재생성하지 않는다.
        # 생성 규칙(회전·요일 슬롯)을 깨고 손수 작성한 특별 카드(예: 헌재 결정 카드)를
        # 매일 cron이 덮어쓰지 않도록 보호. cron이 다시 돌아도 그 날짜는 건너뛴다.
        out_existing = OUTPUT_DIR / f"daily_{target.strftime('%Y-%m-%d')}.json"
        if out_existing.exists():
            try:
                _existing = json.loads(out_existing.read_text(encoding='utf-8'))
            except (json.JSONDecodeError, OSError):
                _existing = None
            if isinstance(_existing, dict) and _existing.get('manual'):
                print(f"  🔒 {out_existing.name} 수동 카드 — 재생성 건너뜀 (manual=true, --force도 보호)")
                results.append((target, _existing))
                last_was_card = False
                continue
            # 멱등화 — 성공 카드는 재생성 안 함 (이중 트리거의 두 번째 실행이 덮어쓰기 방지).
            # 실패·source_only 카드, 그리고 '판례 실패→article 폴백' 날은 통과 → 재생성(자동 재시도).
            if (not args.force and _is_final_daily(_existing)
                    and not _schedule_needs_retry(schedule, target)):
                _st = (_existing.get('cards') or [{}])[0].get('llm_status', _existing.get('status'))
                print(f"  ⏭️ {out_existing.name} 이미 성공 카드({_st}) — 재생성 건너뜀 (--force로 강제 가능)")
                results.append((target, _existing))
                last_was_card = False
                continue
        if last_was_card and gap:
            print(f"  ⏳ 분당 한도 회피 — {gap}초 대기")
            time.sleep(gap)
        content = build_daily(target, indexes, schedule, use_llm=not args.no_llm)
        results.append((target, content))

        if content.get('status') == 'weekend':
            print(f"  🌴 {target.strftime('%Y-%m-%d')} 주말 — 카드 생성 안 함")
            last_was_card = False
            continue
        last_was_card = True
        # 발행 게이트 (2026-10-10 사용자 결정): AI 해설이 없으면 저장하지 않는다.
        # 저장 안 된 날은 같은 날 다음 트리거(멱등 스킵에 안 걸림)가 자동 재시도.
        # --no-llm(개발용)은 예외, --dry-run은 원래 저장 없음.
        _card0 = (content.get('cards') or [{}])[0]
        if not args.no_llm and (
                content.get('status') != 'ok'
                or _card0.get('llm_status') not in PUBLISH_OK_STATUSES):
            print(f"  🚫 {target.strftime('%Y-%m-%d')} 발행 보류 — AI 해설 미생성 "
                  f"(status={content.get('status')}, llm={_card0.get('llm_status')}). "
                  f"저장 안 함, 다음 실행에서 재시도")
            continue
        if not args.dry_run:
            out = OUTPUT_DIR / f"daily_{target.strftime('%Y-%m-%d')}.json"
            tmp = out.with_suffix('.json.tmp')
            with open(tmp, 'w', encoding='utf-8') as f:
                json.dump(content, f, ensure_ascii=False, indent=2)
            os.replace(tmp, out)
            size_kb = out.stat().st_size / 1024
            print(f"  💾 {out.name} ({size_kb:.0f}KB)")
    if not args.dry_run:
        save_schedule(schedule)

    print("\n📊 요약:")
    for target, content in results:
        if content.get('status') == 'ok' and content.get('cards'):
            card = content['cards'][0]
            status = card.get('llm_status', '?')
            mark = '✅' if is_llm_ok(status) else '⚠️'
            # Phase 2 2b-γ: card_type 분기
            if card.get('card_type') == 'case':
                ci = card.get('case_info', {})
                pa = card.get('paired_article', {})
                line = (f"  {mark} {target.strftime('%Y-%m-%d')} 판례 "
                        f"제{pa.get('매핑법률조문', '?')}조 페어링 "
                        f"({ci.get('source')} {ci.get('case_no')}) — {status}")
            else:
                jo = card.get('law_info', {}).get('매핑법률조문', '?')
                line = f"  {mark} {target.strftime('%Y-%m-%d')} 제{jo}조 — {status}"
            if is_llm_ok(status) and isinstance(card.get('learning_content'), dict):
                oneliner = card['learning_content'].get('oneliner', '')
                if oneliner:
                    line += f" — {oneliner[:80]}"
            print(line)
        else:
            print(f"  ⚠️ {target.strftime('%Y-%m-%d')} — {content.get('status')}")

    if args.dry_run:
        print("\n📋 --dry-run: 파일 미저장")


if __name__ == '__main__':
    main()
