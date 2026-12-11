"""新株予約権（MSワラント等）の行使状況を TDnet から集めて DB（SQLite）にする。

    py -3.11 -m kane.warrants update          # 前回の続きから今日まで（初回は31日分。TDnet の一覧は約1か月で消える）
    py -3.11 -m kane.warrants update --days 31
    py -3.11 -m kane.warrants show            # 銘柄ごとの最新（残りの少ない順）。kane_data/warrants_latest.csv にも出す
    py -3.11 -m kane.warrants show --max-cap 300 --min-rate 50

拾う開示：表題に「新株予約権」を含み、行使・発行・割当・取得・消却・払込のどれかを含むもの
（ストック・オプションは除く）。月間行使状況・大量行使・行使完了・新規発行が対象。

安全のため PDF の本文は保存しない。PDF から読むのは「項目名の位置」と「個・株・円の付いた数字」と
「第N回」の N だけ（本文の文章は使わない）。DB に残る文字は表題（80字まで）だけ。

DB: kane_data/warrants.sqlite
  events : 開示1件ごとの数字（pdf が主キー。同じ開示は二度読まない）
  scanned: 一覧を見終わった日付
"""
from __future__ import annotations

import argparse
import csv
import logging
import re
import sqlite3
import time
from datetime import date, datetime, timedelta
from io import BytesIO
from pathlib import Path

from .config import load_baseline, load_config
from .tdnet import fetch, list_url, page_count, parse_list

log = logging.getLogger("kane")

# ---- 表題のふるい分け ----
_TITLE_NEED = "新株予約権"
_TITLE_ANY = ("行使", "発行", "割当", "取得", "消却", "払込")
_TITLE_SKIP = ("ストック・オプション", "ストックオプション", "役員", "従業員", "税制適格", "有償ストック")


def wanted(title: str) -> bool:
    return _TITLE_NEED in title and any(k in title for k in _TITLE_ANY) and not any(k in title for k in _TITLE_SKIP)


def kind_of(title: str) -> str:
    if "完了" in title and "払込" not in title:  # 「行使完了及び月間行使状況」は完了。「払込完了」は発行
        return "完了"
    if "月間" in title:
        return "月間"
    if "大量" in title:
        return "大量"
    if "取得" in title or "消却" in title:
        return "取得消却"
    if any(k in title for k in ("発行", "払込", "割当")):  # 「行使価額修正条項付…の発行」は発行
        return "発行"
    return "行使"


# ---- PDF → 項目名の印と数字の列 ----
_MARKS = [
    ("総数", r"発行(?:総数|個数)|新株予約権の総数"),
    ("月中行使", r"対象月間中に行使"),
    ("交付", r"交付"),
    ("未行使", r"未行使"),
    ("前月末", r"前月末"),
    ("発行済", r"発行済株式"),
    ("下限", r"下限行使価額"),
    ("新株予約権", r"新株予約権"),
]
_TOK = re.compile("|".join(f"(?P<m{i}>{p})" for i, (_, p) in enumerate(_MARKS))
                  + r"|(?P<n>[0-9][0-9,]{0,15})(?P<u>個|株|円)")
_SERIES = re.compile(r"第([0-9０-９]{1,3})回")
_Z2H = str.maketrans("０１２３４５６７８９", "0123456789")


def tokens(text: str) -> list[tuple[str, object]]:
    """[("M","未行使"), ("N",(14300,"個")), ...]。文章そのものは捨てる。"""
    t = re.sub(r"\s+", "", text)
    out: list[tuple[str, object]] = []
    for m in _TOK.finditer(t):
        if m.group("n"):
            try:
                out.append(("N", (int(m.group("n").replace(",", "")), m.group("u"))))
            except ValueError:
                pass
        else:
            for i, (lab, _) in enumerate(_MARKS):
                if m.group(f"m{i}"):
                    out.append(("M", lab))
                    break
    return out


def series_of(text: str) -> int | None:
    m = _SERIES.search(re.sub(r"\s+", "", text))
    return int(m.group(1).translate(_Z2H)) if m else None


def _after(toks, i: int, unit: str, within: int = 4):
    """i の後 within トークン以内で最初の unit 付き数字。"""
    for k, v in toks[i + 1:i + 1 + within]:
        if k == "N" and v[1] == unit:
            return v[0]
    return None


def _marks(toks, lab: str) -> list[int]:
    return [i for i, (k, v) in enumerate(toks) if k == "M" and v == lab]


def parse_numbers(toks, kind: str = "") -> dict:
    """印と数字の並びから項目を取り出す（取れない項目は None）。"""
    d: dict = {}
    unex = [(_after(toks, i, "個"), _after(toks, i, "株", 5)) for i in _marks(toks, "未行使")]
    unex = [u for u in unex if u[0] is not None]
    if kind == "完了" and unex:
        unex = [unex[0], (0, 0)]  # 完了の開示は「月末の未行使」欄が空のことがある
    if unex:
        d["prev_unex"], d["unex"] = unex[0][0], unex[-1][0]
        if unex[-1][1] and unex[-1][0]:
            spu = unex[-1][1] / unex[-1][0]
            d["spu"] = int(spu) if spu == int(spu) else None
    totals = [x for x in (_after(toks, i, "個", 3) for i in _marks(toks, "総数")) if x is not None]
    if totals:
        d["total_units"] = max(totals)
    for i in _marks(toks, "月中行使"):
        v = _after(toks, i, "個", 4)
        if v is not None:
            d["month_units"] = v
            break
    for i in _marks(toks, "交付"):
        v = _after(toks, i, "株", 2)
        if v is not None:
            d["delivered"] = v
            break
    for i in _marks(toks, "発行済"):
        if i > 0 and toks[i - 1] == ("M", "前月末"):
            v = _after(toks, i, "株", 2)
            if v is not None:
                d["issued_prev"] = v
                break
    for i in _marks(toks, "下限"):
        v = _after(toks, i, "円", 3)
        if v is not None and v <= 1_000_000:  # 金額（調達額）を拾わない
            d["lower"] = v
            break
    # 新規発行：最初の「新株予約権 N個」を発行個数として拾う（総数が無いとき）
    if "total_units" not in d:
        for i in _marks(toks, "新株予約権"):
            v = _after(toks, i, "個", 1)
            if v is not None:
                d["new_units"] = v
                break
    # 前月末の未行使より総数が小さいのは読み違い（「月中の行使数」を総数として拾った等）
    if d.get("total_units") is not None and d.get("prev_unex") is not None and d["total_units"] < d["prev_unex"]:
        d.pop("total_units")
    # 行使数・交付株数は「前月末の未行使 − 月末の未行使」を超えない（超えたら別の欄の数字を拾っている）
    if d.get("prev_unex") is not None and d.get("unex") is not None and len(unex) >= 2:
        used = d["prev_unex"] - d["unex"]
        if d.get("month_units") is not None and d["month_units"] > d["prev_unex"]:
            d.pop("month_units")
        if d.get("month_units") is None and used == 0:
            d["month_units"] = 0
        spu = d.get("spu") or 100
        if d.get("delivered") is not None and d["delivered"] > used * spu:
            d.pop("delivered")
        if d.get("delivered") is None and used == 0:
            d["delivered"] = 0
    # 検算：前月末の未行使 − 今月の行使 ＝ 月末の未行使
    if d.get("month_units") is not None and d.get("prev_unex") is not None and len(unex) >= 2:
        d["check"] = "ok" if d["prev_unex"] - d["month_units"] == d["unex"] else "要確認"
    return d


def pdf_tokens(data: bytes, max_pages: int = 6) -> tuple[list, int | None]:
    try:
        from pypdf import PdfReader
    except ImportError:
        log.warning("pypdf が入っていません（pip install pypdf）")
        return [], None
    try:
        r = PdfReader(BytesIO(data))
        text = "".join((p.extract_text() or "") for p in r.pages[:max_pages])
    except Exception as e:
        log.warning("PDF を読めません: %s", e)
        return [], None
    return tokens(text), series_of(text)


# ---- DB ----
_COLS = ["pdf", "day", "time", "code", "name", "kind", "series", "title", "total_units", "new_units", "month_units",
         "prev_unex", "unex", "spu", "delivered", "issued_prev", "lower", "check_"]


def open_db(path: Path) -> sqlite3.Connection:
    db = sqlite3.connect(path)
    db.execute(f"CREATE TABLE IF NOT EXISTS events ({', '.join(c + (' PRIMARY KEY' if c == 'pdf' else '') for c in _COLS)})")
    db.execute("CREATE TABLE IF NOT EXISTS scanned (day TEXT PRIMARY KEY, at TEXT)")
    return db


def save_event(db, row: dict):
    db.execute(f"INSERT OR REPLACE INTO events ({','.join(_COLS)}) VALUES ({','.join('?' * len(_COLS))})",
               [row.get(c) for c in _COLS])


def update(cfg, days: int | None = None, sleep: float = 0.3) -> int:
    db = open_db(cfg.data_dir / "warrants.sqlite")
    today = date.today()
    if days is None:
        last = db.execute("SELECT max(day) FROM scanned").fetchone()[0]
        start = datetime.strptime(last, "%Y%m%d").date() if last else today - timedelta(days=31)
    else:
        start = today - timedelta(days=days)
    seen = {r[0] for r in db.execute("SELECT pdf FROM events")}
    n_new = 0
    d = start
    while d <= today:
        if d.weekday() < 5:
            items = []
            st, body, _ = fetch(list_url(d, 1), timeout=15)
            if st == 200:
                html = body.decode("utf-8", "replace")
                items += parse_list(html)
                for p in range(2, page_count(html) + 1):
                    time.sleep(sleep)
                    st2, b2, _ = fetch(list_url(d, p), timeout=15)
                    if st2 == 200:
                        items += parse_list(b2.decode("utf-8", "replace"))
            for it in items:
                if not wanted(it.title) or it.pdf in seen:
                    continue
                time.sleep(sleep)
                st3, pdf, _ = fetch(it.pdf, timeout=20)
                if st3 != 200:
                    continue
                toks, ser = pdf_tokens(pdf)
                row = {"pdf": it.pdf, "day": d.strftime("%Y%m%d"), "time": it.time, "code": it.code,
                       "name": it.name[:40], "kind": kind_of(it.title), "series": ser, "title": it.title[:80]}
                nums = parse_numbers(toks, row["kind"])
                nums["check_"] = nums.pop("check", None)
                row.update(nums)
                save_event(db, row)
                seen.add(it.pdf)
                n_new += 1
            if st == 200 and d < today:  # 今日の分は夜にもう一度見る
                db.execute("INSERT OR REPLACE INTO scanned VALUES (?,?)", (d.strftime("%Y%m%d"), datetime.now().isoformat()))
            db.commit()
            time.sleep(sleep)
        d += timedelta(days=1)
    db.close()
    return n_new


# ---- 銘柄ごとの最新 ----
def latest(cfg) -> list[dict]:
    db = open_db(cfg.data_dir / "warrants.sqlite")
    db.row_factory = sqlite3.Row
    ev = [dict(r) for r in db.execute("SELECT * FROM events ORDER BY day, time")]
    db.close()
    base = load_baseline(cfg.data_dir)
    out: dict[tuple, dict] = {}
    for e in ev:
        e["kind"] = kind_of(e.get("title") or "") or e["kind"]  # 分類の直しを過去分にも反映
        key = (e["code"], e["series"])
        s = out.setdefault(key, {"code": e["code"], "name": e["name"], "series": e["series"], "total_units": None,
                                 "unex": None, "spu": None, "lower": None, "issued": None, "status": "",
                                 "last_day": "", "last_kind": "", "month_units": None, "check": ""})
        for k in ("total_units", "lower", "spu"):
            if e.get(k) is not None:
                s[k] = max(s[k] or 0, e[k]) if k == "total_units" else e[k]
        if e.get("new_units") and s["total_units"] is None:
            s["total_units"] = e["new_units"]
        if e["kind"] == "完了":
            s["unex"] = 0  # 完了の開示は「月末の未行使」欄が空のことがある
        elif e.get("unex") is not None:
            s["unex"] = e["unex"]
        if e.get("issued_prev") and e["issued_prev"] >= 100_000:
            s["issued"] = e["issued_prev"] + (e.get("delivered") or 0)
        if e["kind"] == "月間":
            s["month_units"] = e.get("month_units")
        s["last_day"], s["last_kind"], s["check"] = e["day"], e["kind"], e.get("check_") or s["check"]
        if e["kind"] == "完了" or e.get("unex") == 0:
            s["status"] = "完了"
        elif e["kind"] == "取得消却":
            s["status"] = "取得消却"
        elif e["kind"] == "発行" and e.get("unex") is None:
            s["status"] = "新規発行"
        elif e["kind"] == "月間" and e.get("month_units") == 0:
            s["status"] = "停止中"
        elif e.get("unex") is not None:
            s["status"] = "行使中"
    rows = []
    for s in out.values():
        spu = s["spu"] or 100
        s["remain_shares"] = s["unex"] * spu if s["unex"] is not None else None
        if s["total_units"] and s["unex"] is not None and s["unex"] > s["total_units"]:
            s["total_units"] = None  # 総数の読み違い（未行使より少ないことはない）
        s["rate_pct"] = round(100 * (1 - s["unex"] / s["total_units"]), 1) if s["unex"] is not None and s["total_units"] else None
        if s["issued"] and s["remain_shares"] and s["issued"] < s["remain_shares"]:
            s["issued"] = None  # 発行済株式数の読み違い（残りより少ないことはない）
        s["remain_pct"] = round(100 * s["remain_shares"] / s["issued"], 1) if s["remain_shares"] is not None and s["issued"] else None
        close = (base.get(s["code"]) or {}).get("last_close")
        s["close"] = close
        s["cap_oku"] = round(close * s["issued"] / 1e8, 1) if close and s["issued"] else None
        rows.append(s)
    # 同じ銘柄で新しい回号が出ていれば印を付ける（重しの復活）
    by_code: dict[str, list] = {}
    for s in rows:
        by_code.setdefault(s["code"], []).append(s)
    for code, ss in by_code.items():
        live = [x for x in ss if x["status"] in ("行使中", "停止中", "新規発行")]
        for x in ss:
            x["other_live"] = len([y for y in live if y is not x])
    rows.sort(key=lambda s: (s["status"] != "行使中", s["remain_pct"] if s["remain_pct"] is not None else 999))
    return rows


_OUT_COLS = ["code", "name", "series", "status", "rate_pct", "unex", "remain_shares", "remain_pct", "total_units",
             "issued", "lower", "close", "cap_oku", "other_live", "last_day", "last_kind", "month_units", "check"]


def show(cfg, max_cap: float | None, min_rate: float | None):
    rows = latest(cfg)
    path = cfg.data_dir / "warrants_latest.csv"
    with open(path, "w", encoding="utf-8-sig", newline="") as f:
        w = csv.DictWriter(f, fieldnames=_OUT_COLS, extrasaction="ignore")
        w.writeheader()
        w.writerows(rows)
    sel = [r for r in rows
           if (max_cap is None or r["cap_oku"] is None or r["cap_oku"] <= max_cap)
           and (min_rate is None or (r["rate_pct"] is not None and r["rate_pct"] >= min_rate))]
    print(f"{'code':5} {'名前':14} {'回':>3} {'状態':6} {'行使率':>6} {'残り株':>12} {'残/発行済':>8} {'下限':>6} {'終値':>7} {'時価億':>7} {'他回':>3} 最終開示")
    for r in sel:
        def f(v, fmt):
            return format(v, fmt) if v is not None else "-"
        print(f"{r['code']:5} {(r['name'] or '')[:14]:14} {f(r['series'], '>3')} {r['status']:6} {f(r['rate_pct'], '>5.1f')}% "
              f"{f(r['remain_shares'], '>12,')} {f(r['remain_pct'], '>7.1f')}% {f(r['lower'], '>6,')} {f(r['close'], '>7,.0f')} "
              f"{f(r['cap_oku'], '>7.1f')} {r['other_live']:>3} {r['last_day']} {r['last_kind']} {r['check']}")
    print(f"\n{len(sel)}件（全{len(rows)}件）→ {path}")


def main():
    logging.basicConfig(level=logging.INFO, format="%(message)s")
    ap = argparse.ArgumentParser()
    ap.add_argument("cmd", choices=["update", "show"])
    ap.add_argument("--days", type=int)
    ap.add_argument("--max-cap", type=float)
    ap.add_argument("--min-rate", type=float)
    ap.add_argument("--config", default="config.toml")
    a = ap.parse_args()
    cfg = load_config(a.config)
    if a.cmd == "update":
        n = update(cfg, a.days)
        print(f"新株予約権の開示 {n}件を追加")
        show(cfg, 300, None)
    else:
        show(cfg, a.max_cap, a.min_rate)


if __name__ == "__main__":
    main()
