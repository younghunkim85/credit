from __future__ import annotations

import difflib
import json
import os
import re
import time
from collections import defaultdict
from datetime import datetime, timedelta, timezone
from pathlib import Path
from typing import Any
from urllib.parse import quote

import feedparser
import requests

KST = timezone(timedelta(hours=9))
ROOT_DIR = Path(__file__).resolve().parent.parent
OUTPUT_PATH = ROOT_DIR / "data" / "briefing.json"

GEMINI_API_KEY = os.getenv("GEMINI_API_KEY", "").strip()
GEMINI_MODELS = [
    os.getenv("GEMINI_MODEL", "gemini-2.5-flash").strip(),
    "gemini-2.5-flash-lite",
]
DART_API_KEY = os.getenv("DART_API_KEY", "").strip()

NOW_KST = datetime.now(KST)
LOOKBACK_HOURS = 72 if NOW_KST.weekday() == 0 else 48
WHEN_TAG = "when:3d" if LOOKBACK_HOURS >= 72 else "when:2d"

EXCLUDE_KEYWORDS = [
    "팝업스토어", "할인전", "프로모션", "이벤트", "신메뉴", "출시 기념",
    "사전예약", "한정판", "시승기", "수상", "선정", "기부", "봉사",
    "사회공헌", "ESG 대상", "협찬", "임직원 콘서트", "굿즈", "체험단",
    "세일", "특가", "경품", "오픈런", "콜라보",
]
CREDIT_KEEP_KEYWORDS = [
    "신용등급", "등급전망", "하향", "상향", "회사채", "유상증자", "차환",
    "차입", "사채", "유동성", "CAPEX", "M&A", "자산매각", "유동화",
    "영업이익", "적자", "흑자", "감사의견", "소송", "과징금", "관세", "보조금",
    "AMPC", "IRA", "부채비율", "지급보증", "우발채무", "PF", "공시", "IPO", "상장",
]

RSS_QUERIES = [
    ("자동차", f"(현대차 OR 기아) (관세 OR 리콜 OR 실적 OR 회사채 OR 투자 OR 소송) {WHEN_TAG}"),
    ("2차전지", f"(LG에너지솔루션 OR SK온) (차환 OR 유상증자 OR 수주 OR 납품 OR 가동률 OR AMPC OR 투자 OR 실적) {WHEN_TAG}"),
    ("롯데그룹", f"(롯데케미칼 OR 롯데지주 OR 롯데물산 OR 롯데캐피탈 OR 롯데렌탈) (자산매각 OR 유동성 OR 회사채 OR 실적 OR 등급) {WHEN_TAG}"),
    ("유통업", f"(롯데쇼핑 OR 신세계 OR 현대백화점) (실적 OR 부채 OR 유동화 OR 회사채 OR 매각 OR 투자) {WHEN_TAG}"),
    ("유통업", f"(이마트 OR 신세계사이먼 OR 한화갤러리아) (실적 OR 부채 OR 차입 OR 유동성 OR 매각 OR 폐점 OR 회사채) {WHEN_TAG}"),
    ("유통업", f"(GS리테일 OR BGF리테일 OR 코리아세븐 OR 이마트24) (실적 OR 부채비율 OR 적자 OR 폐점 OR 회사채 OR 유상증자) {WHEN_TAG}"),
    ("유통업", f"(롯데하이마트 OR 무신사) (실적 OR 적자 OR 부채 OR IPO OR 상장 OR 투자 OR 유동성 OR 회사채) {WHEN_TAG}"),
    ("신평 참고", f"(NICE신용평가 OR 한국신용평가 OR 한국기업평가) (신용등급 OR 전망 OR 리포트) {WHEN_TAG}"),
]

TARGET_CORP_NAMES = {
    "현대자동차", "기아", "LG에너지솔루션", "SK온",
    "롯데지주", "롯데케미칼", "롯데쇼핑", "롯데물산", "롯데캐피탈", "롯데렌탈",
    "신세계", "이마트", "현대백화점", "GS리테일", "BGF리테일",
    "코리아세븐", "이마트24", "롯데하이마트", "신세계사이먼", "한화갤러리아", "무신사",
}

HEADERS = {"User-Agent": "Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 (KHTML, like Gecko) Chrome/124.0.0.0 Safari/537.36"}


def clean_title(title: str) -> str:
    title = re.sub(r"\s*[-|–]\s*[^-|–]+$", "", title)
    title = re.sub(r"\[[^\]]*\]|\([^)]*\)|\"|'|\u201c|\u201d|\u2018|\u2019|…|\.\.\.", " ", title)
    return re.sub(r"\s+", " ", title).strip()


def strip_press_suffix(title: str) -> str:
    return re.sub(r"\s*[-|–]\s*[^-|–]+$", "", title).strip()


def tokenize(text: str) -> set[str]:
    cleaned = clean_title(text).lower()
    tokens = re.findall(r"[가-힣a-z0-9]{2,}", cleaned)
    stop = {"기자", "뉴스", "단독", "속보", "종합", "오늘", "올해", "내년", "관련", "대비", "전망", "우려", "확대"}
    return {t for t in tokens if t not in stop}


def is_similar_text(t1: str, t2: str, jaccard_th: float = 0.36, seq_th: float = 0.54) -> bool:
    c1, c2 = clean_title(t1), clean_title(t2)
    if not c1 or not c2:
        return False
    if difflib.SequenceMatcher(None, c1, c2).ratio() >= seq_th:
        return True
    s1, s2 = tokenize(c1), tokenize(c2)
    if not s1 or not s2:
        return False
    inter = len(s1 & s2)
    union = len(s1 | s2)
    if union > 0 and (inter / union) >= jaccard_th:
        return True
    if inter >= 3 and (inter / min(len(s1), len(s2))) >= 0.5:
        return True
    return False


def parse_rss_datetime(entry: Any) -> datetime | None:
    if hasattr(entry, "published_parsed") and entry.published_parsed:
        return datetime(*entry.published_parsed[:6], tzinfo=timezone.utc).astimezone(KST)
    return None


def fetch_article_snippet(url: str) -> str:
    if not url:
        return ""
    try:
        res = requests.get(url, headers=HEADERS, timeout=8, allow_redirects=True)
        if res.status_code != 200 or "news.google.com" in res.url:
            return ""
        html = res.text
        html = re.sub(r"<(script|style|noscript|header|footer|nav|aside)[^>]*>.*?</\1>", " ", html, flags=re.S | re.I)
        paras = re.findall(r"<p[^>]*>(.*?)</p>", html, flags=re.S | re.I)
        cleaned = []
        for p in paras:
            txt = re.sub(r"<[^>]+>", " ", p)
            txt = re.sub(r"\s+", " ", txt).strip()
            if len(txt) >= 35 and not any(bad in txt for bad in ("무단전재", "재배포 금지", "저작권", "구독", "로그인")):
                cleaned.append(txt)
        return " ".join(cleaned)[:1500]
    except Exception:
        return ""


def fetch_google_news_rss() -> list[dict[str, Any]]:
    cutoff = NOW_KST - timedelta(hours=LOOKBACK_HOURS + 12)
    collected: list[dict[str, Any]] = []
    for track, query in RSS_QUERIES:
        url = f"https://news.google.com/rss/search?q={quote(query)}&hl=ko&gl=KR&ceid=KR:ko"
        try:
            resp = requests.get(url, headers=HEADERS, timeout=15)
            resp.raise_for_status()
            feed = feedparser.parse(resp.text)
            for entry in feed.entries[:10]:
                pub_dt = parse_rss_datetime(entry) or NOW_KST
                if pub_dt < cutoff:
                    continue
                raw_title = (entry.get("title") or "").strip()
                if not raw_title:
                    continue
                source_title = "뉴스"
                if isinstance(entry.get("source"), dict):
                    source_title = entry["source"].get("title", source_title)
                collected.append({
                    "track_hint": track,
                    "title": strip_press_suffix(raw_title),
                    "summary_raw": "",
                    "source": source_title,
                    "url": entry.get("link") or "",
                    "published_at": pub_dt,
                })
        except Exception as exc:
            print(f"[WARN] RSS fetch failed for {track}: {exc}")
    return collected


def fetch_dart_disclosures() -> list[dict[str, Any]]:
    if not DART_API_KEY:
        return []
    bgn_de = (NOW_KST - timedelta(hours=LOOKBACK_HOURS)).strftime("%Y%m%d")
    end_de = NOW_KST.strftime("%Y%m%d")
    url = "https://opendart.fss.or.kr/api/list.json"
    params = {"crtfc_key": DART_API_KEY, "bgn_de": bgn_de, "end_de": end_de, "page_no": 1, "page_count": 100}
    collected: list[dict[str, Any]] = []
    try:
        data = requests.get(url, params=params, timeout=15).json()
        if data.get("status") != "000":
            return []
        for row in data.get("list", []):
            corp = row.get("corp_name", "")
            if corp not in TARGET_CORP_NAMES:
                continue
            pub_dt = datetime.strptime(row.get("rcept_dt", end_de), "%Y%m%d").replace(tzinfo=KST)
            rcp_no = row.get("rcept_no", "")
            collected.append({
                "track_hint": "DART 공시",
                "title": f"[{corp}] {row.get('report_nm', '').strip()}",
                "summary_raw": f"제출인: {row.get('flr_nm', corp)} / 비고: {row.get('rm', '')}",
                "source": "DART 전자공시",
                "url": f"https://dart.fss.or.kr/dsaf001/main.do?rcpNo={rcp_no}",
                "published_at": pub_dt,
            })
    except Exception as exc:
        print(f"[WARN] DART fetch failed: {exc}")
    return collected


def stage1_filter_and_dedupe(raw_items: list[dict[str, Any]]) -> tuple[list[dict[str, Any]], list[dict[str, Any]]]:
    kept, filtered_logs = [], []
    for idx, item in enumerate(raw_items, start=1):
        title = item["title"]
        hit_exclude = [kw for kw in EXCLUDE_KEYWORDS if kw in title]
        hit_keep = [kw for kw in CREDIT_KEEP_KEYWORDS if kw in title]
        if hit_exclude and not hit_keep:
            filtered_logs.append({
                "id": f"fl-rule-{idx}", "stage": "1차 규칙 제외", "source": item["source"],
                "entity": item["track_hint"], "title": title,
                "reason": f"제외 키워드 감지: {', '.join(hit_exclude)}",
            })
            continue
        dup_of = next((ex["title"] for ex in kept if is_similar_text(title, ex["title"])), None)
        if dup_of:
            filtered_logs.append({
                "id": f"fl-dup-{idx}", "stage": "중복 제거", "source": item["source"],
                "entity": item["track_hint"], "title": title,
                "reason": f"유사 기사 중복 제거 (대표: {clean_title(dup_of)[:26]}...)",
            })
            continue
        kept.append(item)
    return kept, filtered_logs


def select_balanced_candidates(candidates: list[dict[str, Any]], limit: int = 24) -> list[dict[str, Any]]:
    buckets: dict[str, list[dict[str, Any]]] = defaultdict(list)
    for c in candidates:
        buckets[c["track_hint"]].append(c)
    order = ["DART 공시", "유통업", "롯데그룹", "자동차", "2차전지", "신평 참고"]
    selected: list[dict[str, Any]] = []
    while len(selected) < limit:
        added = False
        for key in order:
            if buckets[key]:
                selected.append(buckets[key].pop(0))
                added = True
                if len(selected) >= limit:
                    break
        if not added:
            break
    return selected


def analyze_batch_with_gemini(batch: list[dict[str, Any]]) -> list[dict[str, Any]] | None:
    if not GEMINI_API_KEY:
        return None
    items_block = []
    for i, item in enumerate(batch):
        body_text = item.get("body_text") or item.get("summary_raw") or "(본문 미추출 — 제목과 출처 기반으로 신용평가 맥락을 분석하세요)"
        items_block.append(
            f"[{i}] 출처: {item['source']} | 힌트: {item['track_hint']}\n"
            f"제목: {item['title']}\n"
            f"본문발췌: {body_text[:900]}"
        )

    prompt = f"""당신은 한국 신용평가 애널리스트의 출근길 오디오 브리핑을 작성하는 전문 분석가입니다.
아래 {len(batch)}건의 공시/뉴스 각각에 대해 광고·홍보 여부를 가리고, 신용평가 관점에서 음성으로 들었을 때 1건당 30초~1분(약 250~350자) 분량의 명쾌한 요약과 신용평가 영향을 JSON 배열로 반환하세요.

[규칙]
1. 홍보·할인·팝업·수상·CSR·단순 주가 시황은 is_promotional=true, is_credit_relevant=false, score=1~2 처리.
2. headline에는 언론사명을 절대 넣지 말고 핵심만 1문장(25~40자)으로 작성.
3. summary 배열은 반드시 3~4개의 완결된 구어체 문장으로 작성하며, headline을 그대로 반복하지 말 것:
   - 1~2번째 문장: 기사/공시의 핵심 사실, 배경, 구체적 금액·비율·규모 설명
   - 3번째 문장: 신용평가 관점 영향 (현금흐름, 영업이익, 부채비율, 유동성·차환, 등급 전망에 미치는 실질적 영향)
   - 4번째 문장(선택): 향후 애널리스트가 추적해야 할 핵심 모니터링 포인트
4. track 허용값: "자동차", "2차전지", "롯데그룹", "유통업", "신평 참고"
5. credit_direction 허용값: "긍정", "중립", "부정"

[입력 기사 목록]
{chr(10).join(items_block)}

[반환 형식: 입력 순서대로 idx(0~{len(batch)-1})를 포함한 순수 JSON 배열]
[
  {{
    "idx": 0,
    "is_credit_relevant": true,
    "is_promotional": false,
    "score": 4,
    "track": "2차전지",
    "entities": ["SK온"],
    "event_type": "수주·실적",
    "credit_direction": "부정",
    "headline": "SK온 향 양극재 납품 계약 규모 대폭 축소",
    "summary": [
      "핵심 사실과 금액·비율 배경을 설명하는 첫 번째 문장입니다.",
      "추가 맥락과 사업적 의미를 풀어주는 두 번째 문장입니다.",
      "신용평가 관점에서 현금흐름과 가동률, 부채상환능력에 미치는 영향을 짚어주는 세 번째 문장입니다.",
      "향후 분기 실적과 차입 구조에서 확인해야 할 모니터링 포인트입니다."
    ],
    "group_spillover_note": "그룹 계열사 전이 가능성이 있을 때만 1문장, 없으면 null",
    "llm_reason": "판별 근거 1문장"
  }}
]"""

    payload = {
        "contents": [{"parts": [{"text": prompt}]}],
        "generationConfig": {"temperature": 0.2, "responseMimeType": "application/json"},
    }
    for model in dict.fromkeys(m for m in GEMINI_MODELS if m):
        endpoint = f"https://generativelanguage.googleapis.com/v1beta/models/{model}:generateContent?key={GEMINI_API_KEY}"
        for attempt in range(2):
            try:
                res = requests.post(endpoint, json=payload, timeout=45)
                if res.status_code == 429:
                    print(f"[WARN] {model} 429 rate limit, sleeping 15s...")
                    time.sleep(15)
                    continue
                if res.status_code != 200:
                    print(f"[WARN] {model} HTTP {res.status_code}: {res.text[:200]}")
                    break
                text = res.json()["candidates"][0]["content"]["parts"][0]["text"]
                parsed = json.loads(text)
                if isinstance(parsed, list):
                    return parsed
            except Exception as exc:
                print(f"[WARN] {model} error: {exc}")
                time.sleep(3)
    return None


def dedupe_final_items(items: list[dict[str, Any]], filtered_logs: list[dict[str, Any]]) -> list[dict[str, Any]]:
    unique: list[dict[str, Any]] = []
    for idx, item in enumerate(items, start=1):
        ents = set(item.get("entities") or [])
        text_a = f"{item.get('headline', '')} {item.get('originalTitle', '')}"
        is_dup = False
        for ex in unique:
            ex_ents = set(ex.get("entities") or [])
            text_b = f"{ex.get('headline', '')} {ex.get('originalTitle', '')}"
            same_entity = bool(ents & ex_ents)
            if is_similar_text(text_a, text_b, jaccard_th=0.30, seq_th=0.48):
                is_dup = True
            elif same_entity and item.get("eventType") == ex.get("eventType") and is_similar_text(text_a, text_b, jaccard_th=0.20, seq_th=0.40):
                is_dup = True
            if is_dup:
                filtered_logs.append({
                    "id": f"fl-merge-{idx}", "stage": "중복 제거", "source": item.get("source", ""),
                    "entity": (item.get("entities") or [item.get("track", "")])[0],
                    "title": item.get("originalTitle") or item.get("headline", ""),
                    "reason": f"동일 사건 중복 통합 (유지: {ex.get('headline', '')[:26]}...)",
                })
                break
        if not is_dup:
            unique.append(item)
    return unique


def main() -> None:
    raw_items = fetch_dart_disclosures() + fetch_google_news_rss()
    candidates, filtered_logs = stage1_filter_and_dedupe(raw_items)
    selected = select_balanced_candidates(candidates, limit=24)
    print(f"[INFO] Raw={len(raw_items)}, Stage1 kept={len(candidates)}, Selected={len(selected)}")

    for item in selected:
        if item["source"] != "DART 전자공시":
            item["body_text"] = fetch_article_snippet(item["url"])

    briefing_items: list[dict[str, Any]] = []
    batch_size = 6
    global_idx = 0

    for start in range(0, len(selected), batch_size):
        batch = selected[start:start + batch_size]
        results = analyze_batch_with_gemini(batch)
        by_idx = {int(r.get("idx", -1)): r for r in (results or []) if isinstance(r, dict)}

        for local_i, item in enumerate(batch):
            global_idx += 1
            hours_ago = max(1, int((NOW_KST - item["published_at"]).total_seconds() // 3600))
            pub_label = f"{item['published_at'].strftime('%m/%d %H:%M')} ({hours_ago}시간 전)"
            src_type = "DART 공시" if item["source"] == "DART 전자공시" else ("신평 참고" if item["track_hint"] == "신평 참고" else "기사")
            analyzed = by_idx.get(local_i)

            if analyzed is None:
                continue

            score = int(analyzed.get("score") or 1)
            if analyzed.get("is_promotional") or not analyzed.get("is_credit_relevant") or score < 3:
                filtered_logs.append({
                    "id": f"fl-llm-{global_idx}", "stage": "2차 LLM 제외", "source": item["source"],
                    "entity": (analyzed.get("entities") or [item["track_hint"]])[0],
                    "title": item["title"],
                    "reason": f"LLM 판별 {score}점: {analyzed.get('llm_reason', '신용평가 영향도 낮음')}",
                })
                continue

            summary_list = [s.strip() for s in (analyzed.get("summary") or []) if isinstance(s, str) and s.strip()]
            briefing_items.append({
                "id": f"cb-{NOW_KST.strftime('%m%d')}-{global_idx:02d}",
                "hoursAgo": hours_ago,
                "publishedAt": item["published_at"].strftime("%Y-%m-%d %H:%M"),
                "publishedLabel": pub_label,
                "sourceType": src_type,
                "originalTitle": item["title"],
                "source": item["source"],
                "track": analyzed.get("track", "유통업"),
                "entities": analyzed.get("entities") or [],
                "eventType": analyzed.get("event_type", "일반"),
                "creditDirection": analyzed.get("credit_direction", "중립"),
                "score": score,
                "headline": analyzed.get("headline", item["title"][:45]),
                "summary": summary_list,
                "groupSpilloverNote": analyzed.get("group_spillover_note"),
                "llmReason": analyzed.get("llm_reason", "신용평가 유의미 이벤트로 판별됨"),
                "url": item["url"],
            })

        if start + batch_size < len(selected):
            time.sleep(5)

    briefing_items.sort(key=lambda x: (-x["score"], 0 if x.get("groupSpilloverNote") else 1, x["hoursAgo"]))
    briefing_items = dedupe_final_items(briefing_items, filtered_logs)

    OUTPUT_PATH.parent.mkdir(parents=True, exist_ok=True)
    OUTPUT_PATH.write_text(json.dumps({
        "generatedAt": NOW_KST.strftime("%Y.%m.%d (%a) %H:%M KST"),
        "windowHours": LOOKBACK_HOURS,
        "mode": "live" if GEMINI_API_KEY else "rss-only",
        "items": briefing_items,
        "filteredLogs": filtered_logs,
    }, ensure_ascii=False, indent=2), encoding="utf-8")
    print(f"[DONE] Saved {len(briefing_items)} items, {len(filtered_logs)} filtered.")


if __name__ == "__main__":
    main()