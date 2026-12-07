#!/usr/bin/env python3
"""paper-watch: 航空宇宙ジャーナルの新着監視と高引用論文の推薦を ntfy でプッシュ通知する。

使い方:
    python watcher.py new         # 新着チェック(数時間おき)
    python watcher.py recommend   # 高引用論文の推薦(毎朝)
    python watcher.py new --dry-run   # 通知を送らず、状態も保存せず、結果だけ表示

標準ライブラリのみで動作 (Python 3.11 以上)。
環境変数 NTFY_TOPIC に ntfy のトピック名を入れる。
"""
from __future__ import annotations

import argparse
import datetime as dt
import html
import json
import os
import random
import re
import sys
import time
import tomllib
import urllib.error
import urllib.parse
import urllib.request
import xml.etree.ElementTree as ET
from pathlib import Path

ROOT = Path(__file__).resolve().parent
STATE_PATH = ROOT / "state" / "state.json"
FEED_PATH = ROOT / "feed.json"
CROSSREF = "https://api.crossref.org"
ARXIV = "https://export.arxiv.org/api/query"
SELECT = "DOI,title,author,container-title,created,abstract,is-referenced-by-count,type,issued,URL"


# ------------------------------------------------------------------ 共通
def load_config() -> dict:
    with open(ROOT / "config.toml", "rb") as f:
        return tomllib.load(f)


def load_state() -> dict:
    if STATE_PATH.exists():
        return json.loads(STATE_PATH.read_text(encoding="utf-8"))
    return {"seen": {}, "recommended": [], "initialized": False}


def save_state(state: dict) -> None:
    cutoff = (dt.date.today() - dt.timedelta(days=120)).isoformat()
    state["seen"] = {k: v for k, v in state["seen"].items() if v >= cutoff}
    STATE_PATH.parent.mkdir(exist_ok=True)
    STATE_PATH.write_text(json.dumps(state, ensure_ascii=False, indent=1, sort_keys=True), encoding="utf-8")


def http_get(url: str, mailto: str, tries: int = 4) -> bytes:
    req = urllib.request.Request(url, headers={"User-Agent": f"paper-watch/1.0 (mailto:{mailto})"})
    for attempt in range(tries):
        try:
            with urllib.request.urlopen(req, timeout=60) as r:
                return r.read()
        except urllib.error.HTTPError as e:
            if e.code in (429, 500, 502, 503, 504) and attempt < tries - 1:
                time.sleep(5 * (attempt + 1))
                continue
            raise
        except (urllib.error.URLError, TimeoutError):
            if attempt < tries - 1:
                time.sleep(5 * (attempt + 1))
                continue
            raise
    raise RuntimeError("unreachable")


def clean(text: str | None) -> str:
    """JATS/HTML タグと余分な空白を落とす。"""
    if not text:
        return ""
    text = re.sub(r"<[^>]+>", " ", text)
    return re.sub(r"\s+", " ", html.unescape(text)).strip()


def score(title: str, abstract: str, cfg: dict, need_context: bool = True) -> tuple[int, list[str]]:
    """キーワード採点。(合計点, 合致した分野ラベル) を返す。

    タイトルでの合致は3点、要旨のみでの合致は1点。宇宙分野の文脈語が1つも無い論文は
    0点にする(レーダーやロボット一般の論文が "data-driven" などで紛れ込むのを防ぐ)。
    """
    t, a = title.lower(), abstract.lower()
    if need_context and not any(c in t or c in a for c in cfg["context"]["terms"]):
        return 0, []
    total, labels = 0, []
    for group in cfg["keywords"].values():
        pts = sum(3 if k in t else 1 if k in a else 0 for k in group["strong"])
        if pts:
            support = sum(1 for k in group.get("support", []) if k in t or k in a)
            total += pts + min(support, 2)
            if pts >= 3:
                labels.append(group["label"])
    return total, labels


SKIP_TITLE = re.compile(r"^(corrigendum|erratum|correction|editorial|retraction|publisher.s note|preface)\b", re.I)


# ------------------------------------------------------------------ 取得
def crossref_item(it: dict, source: str | None = None) -> dict | None:
    title = clean(" ".join(it.get("title") or []))
    doi = it.get("DOI")
    if not title or not doi:
        return None
    authors = [a.get("family") or a.get("name") or "" for a in it.get("author", [])]
    authors = [a for a in authors if a]
    year = ((it.get("issued") or {}).get("date-parts") or [[None]])[0][0]
    return {
        "id": doi.lower(),
        "title": title,
        "authors": authors,
        "source": source or clean(" ".join(it.get("container-title") or [])) or "?",
        "url": f"https://doi.org/{doi}",
        "abstract": clean(it.get("abstract")),
        "citations": it.get("is-referenced-by-count", 0),
        "year": year,
    }


def crossref_works(path: str, params: dict, mailto: str) -> list[dict]:
    params = {**params, "mailto": mailto, "select": SELECT}
    url = f"{CROSSREF}{path}?{urllib.parse.urlencode(params)}"
    data = json.loads(http_get(url, mailto))
    return data["message"]["items"]


def fetch_journal_new(j: dict, since: str, mailto: str) -> list[dict]:
    items = crossref_works(
        "/works",
        {"filter": f"issn:{j['issn']},from-created-date:{since},type:journal-article", "sort": "created", "order": "desc", "rows": 200},
        mailto,
    )
    out = [crossref_item(it, j["name"]) for it in items]
    return [p for p in out if p]


def fetch_conference_new(cfg: dict, since: str, mailto: str) -> list[dict]:
    conf = cfg["conference"]
    out: dict[str, dict] = {}
    for q in conf["queries"]:
        items = crossref_works(
            "/works",
            {
                "filter": f"prefix:{conf['doi_prefix']},type:proceedings-article,from-created-date:{since}",
                "query.bibliographic": q,
                "rows": 100,
            },
            mailto,
        )
        for it in items:
            p = crossref_item(it)
            if p:
                out[p["id"]] = p
        time.sleep(1)
    return list(out.values())


def fetch_arxiv_new(cfg: dict, since: dt.date, mailto: str) -> list[dict]:
    ax = cfg["arxiv"]
    cats = " OR ".join(f"cat:{c}" for c in ax["categories"])
    params = {
        "search_query": f"({cats})",
        "sortBy": "submittedDate",
        "sortOrder": "descending",
        "max_results": ax["max_results"],
    }
    root = ET.fromstring(http_get(f"{ARXIV}?{urllib.parse.urlencode(params)}", mailto))
    ns = {"a": "http://www.w3.org/2005/Atom"}
    out = []
    for e in root.findall("a:entry", ns):
        published = (e.findtext("a:published", "", ns) or "")[:10]
        if published and published < since.isoformat():
            continue
        url = e.findtext("a:id", "", ns)
        arxiv_id = re.sub(r"v\d+$", "", url.rsplit("/abs/", 1)[-1])
        out.append(
            {
                "id": f"arxiv:{arxiv_id}",
                "title": clean(e.findtext("a:title", "", ns)),
                "authors": [a.findtext("a:name", "", ns).split()[-1] for a in e.findall("a:author", ns)],
                "source": "arXiv",
                "url": f"https://arxiv.org/abs/{arxiv_id}",
                "abstract": clean(e.findtext("a:summary", "", ns)),
                "citations": 0,
                "year": int(published[:4]) if published else None,
            }
        )
    return out


# ------------------------------------------------------------------ 通知
def author_line(p: dict) -> str:
    a = p["authors"]
    if not a:
        return ""
    return a[0] + (" et al." if len(a) > 1 else "")


def send(topic: str | None, title: str, message: str, click: str | None = None,
         tags: list[str] | None = None, priority: int = 3, dry: bool = False) -> None:
    if dry or not topic:
        print(f"--- [{title}]\n{message}\n    {click or ''}")
        return
    body = {"topic": topic, "title": title[:200], "message": message[:3500], "tags": tags or [], "priority": priority}
    if click:
        body["click"] = click
        body["actions"] = [{"action": "view", "label": "論文を開く", "url": click}]
    server = os.environ.get("NTFY_SERVER", "https://ntfy.sh")
    req = urllib.request.Request(server, data=json.dumps(body).encode("utf-8"),
                                 headers={"Content-Type": "application/json"})
    with urllib.request.urlopen(req, timeout=30) as r:
        r.read()
    time.sleep(0.5)


def update_feed(kind: str, papers: list[dict]) -> None:
    feed = json.loads(FEED_PATH.read_text(encoding="utf-8")) if FEED_PATH.exists() else {"new": [], "recommend": []}
    stamp = dt.datetime.now(dt.timezone.utc).isoformat(timespec="minutes")
    entries = [
        {"title": p["title"], "authors": author_line(p), "source": p["source"], "url": p["url"],
         "citations": p.get("citations", 0), "labels": p.get("labels", []), "at": stamp}
        for p in papers
    ]
    feed[kind] = entries if kind == "recommend" else (entries + feed.get("new", []))[:50]
    feed["updated"] = stamp
    FEED_PATH.write_text(json.dumps(feed, ensure_ascii=False, indent=1), encoding="utf-8")


# ------------------------------------------------------------------ new
def run_new(cfg: dict, state: dict, topic: str | None, dry: bool) -> None:
    g = cfg["general"]
    since = dt.date.today() - dt.timedelta(days=g["lookback_days"])
    today = dt.date.today().isoformat()
    candidates: list[dict] = []
    errors: list[str] = []

    for j in cfg["journal"]:
        try:
            for p in fetch_journal_new(j, since.isoformat(), g["mailto"]):
                p["all"] = j.get("all", False)
                candidates.append(p)
        except Exception as e:  # 1誌の失敗で全体を止めない
            errors.append(f"{j['name']}: {e}")
        time.sleep(1)
    if cfg["conference"].get("enabled"):
        try:
            candidates += fetch_conference_new(cfg, since.isoformat(), g["mailto"])
        except Exception as e:
            errors.append(f"AIAA conference: {e}")
    if cfg["arxiv"].get("enabled"):
        try:
            candidates += fetch_arxiv_new(cfg, since, g["mailto"])
        except Exception as e:
            errors.append(f"arXiv: {e}")

    fresh = [p for p in candidates if p["id"] not in state["seen"]]
    hits = []
    for p in fresh:
        if SKIP_TITLE.match(p["title"]):
            continue
        s, labels = score(p["title"], p["abstract"], cfg)
        p["score"], p["labels"] = s, labels
        if s >= g["notify_threshold"] or (p.get("all") and p["source"] != "arXiv"):
            hits.append(p)
    hits.sort(key=lambda p: p["score"], reverse=True)
    print(f"candidates={len(candidates)} fresh={len(fresh)} hits={len(hits)} errors={len(errors)}")
    for e in errors:
        print("ERROR", e, file=sys.stderr)

    if not state.get("initialized"):
        # 初回は既存分を既読にするだけ(大量通知を防ぐ)
        send(topic, "paper-watch 設定完了",
             f"監視を開始しました。現在の該当論文 {len(hits)} 件は既読扱いにし、次回以降の新着から通知します。",
             tags=["white_check_mark"], dry=dry)
        state["initialized"] = True
    else:
        top, rest = hits[: g["max_notifications"]], hits[g["max_notifications"]:]
        for p in top:
            label = "/".join(p["labels"]) or "新着"
            send(topic, f"[{label}] {p['source']}", f"{p['title']}\n{author_line(p)}",
                 click=p["url"], tags=["satellite"], priority=4 if p["score"] >= 9 else 3, dry=dry)
        if rest:
            lines = [f"・{p['title']} ({p['source']})\n  {p['url']}" for p in rest[:20]]
            send(topic, f"ほかに新着 {len(rest)} 件", "\n".join(lines), tags=["books"], priority=2, dry=dry)
        if hits and not dry:
            update_feed("new", hits)

    if errors and len(errors) >= 3:
        send(topic, "paper-watch: 取得エラー", "\n".join(errors)[:1000], tags=["warning"], priority=2, dry=dry)
    for p in fresh:
        state["seen"][p["id"]] = today
    if errors and not candidates:
        sys.exit(1)


# ------------------------------------------------------------------ recommend
def run_recommend(cfg: dict, state: dict, topic: str | None, dry: bool) -> None:
    g = cfg["general"]
    issn_filter = ",".join(f"issn:{j['issn']}" for j in cfg["journal"])
    this_year = dt.date.today().year
    done = set(state.get("recommended", []))
    rng = random.Random(dt.date.today().toordinal())

    topics = list(cfg["recommend"])
    order: list[dict] = []
    while topics and len(order) < g["recommend_count"] + 3:  # 予備を数テーマ
        pick = rng.choices(topics, weights=[t["weight"] for t in topics])[0]
        topics.remove(pick)
        order.append(pick)

    picks: list[dict] = []
    for t in order:
        if len(picks) >= g["recommend_count"]:
            break
        try:
            items = crossref_works(
                "/works",
                {"filter": f"{issn_filter},type:journal-article,from-pub-date:{g['recommend_from_year']}",
                 "query.bibliographic": t["query"], "rows": 200},
                g["mailto"],
            )
        except Exception as e:
            print("ERROR", t["topic"], e, file=sys.stderr)
            continue
        group = {t["group"]: cfg["keywords"][t["group"]]}
        pool = []
        for it in items:
            p = crossref_item(it)
            if not p or p["id"] in done or any(p["id"] == q["id"] for q in picks):
                continue
            s, _ = score(p["title"], p["abstract"], {"keywords": group}, need_context=False)
            text = (p["title"] + " " + p["abstract"]).lower()
            if t.get("must") and not any(m in text for m in t["must"]):
                continue
            if s < 3 or p["citations"] < g["recommend_min_citations"]:
                continue
            age = max(1, this_year - (p["year"] or this_year) + 1)
            # 総引用数と年あたり引用数の両方を見て、古典と近年の注目論文をどちらも拾う
            p["rank"] = p["citations"] ** 0.5 * (p["citations"] / age) ** 0.5
            p["topic"] = t["topic"]
            pool.append(p)
        pool.sort(key=lambda p: p["rank"], reverse=True)
        if pool:
            picks.append(rng.choice(pool[:5]))  # 上位5本から1本(毎日同じ顔ぶれにならないように)
        time.sleep(1)

    print(f"recommendations={len(picks)}")
    for i, p in enumerate(picks, 1):
        send(topic, f"今日の高引用論文 {i}/{len(picks)}: {p['topic']}",
             f"{p['title']}\n{author_line(p)} ({p['year']}) {p['source']}\n被引用 {p['citations']} 回",
             click=p["url"], tags=["star"], priority=3, dry=dry)
        state.setdefault("recommended", []).append(p["id"])
    if picks and not dry:
        update_feed("recommend", picks)
    if not picks:
        sys.exit(1)


def main() -> None:
    ap = argparse.ArgumentParser()
    ap.add_argument("mode", choices=["new", "recommend"])
    ap.add_argument("--dry-run", action="store_true")
    args = ap.parse_args()
    cfg, state = load_config(), load_state()
    topic = os.environ.get("NTFY_TOPIC")
    if not topic and not args.dry_run:
        sys.exit("NTFY_TOPIC が設定されていません")
    if args.dry_run and args.mode == "new":
        state["initialized"] = True
    (run_new if args.mode == "new" else run_recommend)(cfg, state, topic, args.dry_run)
    if not args.dry_run:
        save_state(state)


if __name__ == "__main__":
    main()
