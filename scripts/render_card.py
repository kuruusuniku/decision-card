#!/usr/bin/env python3
"""判断カード (decision-card) の材料 (JSON) を確かめ、1 枚で完結する HTML か Markdown にする。

使い方:
  python3 render_card.py card.json --check              # 確かめるだけ
  python3 render_card.py card.json --html card.html     # 図つきの 1 枚のページ (外部の読み込みなし)
  python3 render_card.py card.json --md card.md         # チャットや Slack に貼る Markdown をファイルに書く
  python3 render_card.py card.json --markdown           # Markdown を標準出力に出す

形が違えば、違う項目をまとめて標準エラーに出し、終了コード 2。何も書かない。
成果物のファイル (テキスト・画像) はページの中に埋め込む。ファイルは材料 (card.json) と同じディレクトリか、
その下にあるものだけ (相対パスは材料のディレクトリから数える)。
Python 3.9 以上の標準ライブラリだけで動く。
"""
from __future__ import annotations

import argparse
import base64
import html
import json
import os
import re
import stat
import sys
import ipaddress
import unicodedata
import urllib.parse
from pathlib import Path

TEMPLATE = Path(__file__).resolve().parent.parent / "assets" / "template.html"

CARD_MAX = 64 * 1024            # 材料のファイルの上限 (バイト)
TEXT_MAX = 256 * 1024           # 成果物のテキストの上限 (バイト)
IMAGE_MAX = 5 * 1024 * 1024     # 成果物の画像の上限 (バイト)
QUOTE_MAX = 600                 # Markdown で本文に引用するテキストの成果物の上限 (字)
BAD = ("Cc", "Cf", "Cs", "Zl", "Zp")  # 欄に入れない文字 (制御・書式・サロゲート・行の区切り)。複数行の欄の改行だけは許す
TEXT_OK_CONTROLS = "\t\n\r"           # 成果物のテキストで許す制御文字
BIDI = set("‪‫‬‭‮⁦⁧⁨⁩‎‏؜")  # 文字の向きを変える文字
URL_BAD = set("\"'<>`\\")
KINDS = ("ask", "confirm", "report")
MARKS = ("ok", "warn", "ng")
KEYS = ("title", "kind", "context", "author", "background", "synopsis", "problem", "creative", "alternatives",
        "rationale", "plan", "outlook", "deliverables", "why", "weakness", "choices", "slides")
# 鍵: (下限, 上限, 複数行を許すか)
TEXTS = {
    "title": (1, 80, False), "context": (0, 40, False), "author": (0, 60, False), "background": (1, 200, True),
    "synopsis": (0, 300, True), "problem": (1, 200, True), "plan": (1, 200, True), "outlook": (0, 120, True),
    "why": (0, 100, True), "weakness": (0, 160, True),
}
MARKUP = re.compile(r"\A﻿?\s*<[A-Za-z!?/]")


class CardError(ValueError):
    """材料の形が違う。文はそのまま人 (と AI) に見せる。複数の誤りは改行でつなぐ"""


def _text(value, where: str, low: int, high: int, multiline: bool = False) -> str:
    if not isinstance(value, str):
        raise CardError(f"{where}: 文字列にしてください")
    for c in value:
        if c != "\n" and unicodedata.category(c) in BAD:
            raise CardError(f"{where}: 制御文字・書式文字は使えません (U+{ord(c):04X})")
    value = value.strip()
    if not multiline and "\n" in value:   # 前後の改行は外す。間の改行は、1 行の欄では断る
        raise CardError(f"{where}: 改行は使えません (1 行で書いてください)")
    if not low <= len(value) <= high:
        raise CardError(f"{where}: {low}〜{high} 字にしてください (今は {len(value)} 字)")
    return value


def _bool(value, where: str) -> bool:
    if not isinstance(value, bool):
        raise CardError(f"{where}: true か false にしてください")
    return value


def _index(value, where: str, n: int) -> int:
    if isinstance(value, bool) or not isinstance(value, int) or not 0 <= value < n:
        raise CardError(f"{where}: 0〜{n - 1} の整数 (箱の番号) にしてください")
    return value


def _list(value, where: str, high: int, low: int = 0) -> list:
    if not isinstance(value, list) or not low <= len(value) <= high:
        raise CardError(f"{where}: {low}〜{high} 個の配列にしてください")
    return value


def _obj(value, where: str, keys: tuple, required: tuple = ()) -> dict:
    if not isinstance(value, dict):
        raise CardError(f"{where}: object ({{...}}) にしてください")
    extra = [k for k in value if k not in keys]
    if extra:
        raise CardError(f"{where}: 知らない鍵です: {', '.join(ascii(k) for k in extra)}")
    missing = [k for k in required if k not in value]
    if missing:
        raise CardError(f"{where}: 鍵が足りません: {', '.join(missing)}")
    return value


def _url(value, where: str) -> str:
    url = _text(value, where, 1, 300)
    refused = CardError(f"{where}: https:// で始まり、宛先 (ホスト) のある 300 字までの URL にしてください "
                        "(空白・引用符・<>`\\ は不可)")
    if not url.startswith("https://") or any(c.isspace() or c in URL_BAD for c in url):
        raise refused
    try:
        parts = urllib.parse.urlsplit(url)
        host = parts.hostname
        if host and "[" in parts.netloc:   # [IPv6] の形なら、中身が本当に IP であること
            ipaddress.ip_address(host)
    except ValueError:
        host = None
    if not host:
        raise refused
    return url


def _read_regular(path: Path, limit: int, where: str) -> bytes:
    """普通のファイルだけを、limit + 1 バイトまで読む (名前付きパイプやデバイスで待たない)。"""
    try:
        fd = os.open(str(path), os.O_RDONLY | os.O_NONBLOCK)
    except (OSError, ValueError) as e:
        raise CardError(f"{where}: ファイルを開けません ({getattr(e, 'strerror', None) or type(e).__name__})") from None
    try:
        if not stat.S_ISREG(os.fstat(fd).st_mode):
            raise CardError(f"{where}: 普通のファイルではありません")
        with os.fdopen(fd, "rb") as handle:
            fd = None
            return handle.read(limit + 1)
    finally:
        if fd is not None:
            os.close(fd)


def _file(value, where: str, base: Path) -> dict:
    """成果物のファイルを読み、埋め込む形 ({"text"} か {"image": data URI}) にする。

    共有するページに埋め込むので、材料と同じディレクトリかその下のファイルだけを読む (リンクで外を指すものも断る)。
    """
    raw = _text(value, where, 1, 1000)
    path = Path(os.path.expanduser(raw))
    if not path.is_absolute():
        path = base / path
    real = os.path.realpath(str(path))
    root = os.path.realpath(str(base))
    if not real.startswith(root + os.sep):
        raise CardError(f"{where}: 材料 (card.json) と同じディレクトリか、その下のファイルにしてください")
    data = _read_regular(Path(real), IMAGE_MAX, where)
    if not data:
        raise CardError(f"{where}: 空のファイルです")
    mime = None
    if data.startswith(b"\x89PNG\r\n\x1a\n"):
        mime = "image/png"
    elif data.startswith(b"\xff\xd8\xff"):
        mime = "image/jpeg"
    elif data[:6] in (b"GIF87a", b"GIF89a"):
        mime = "image/gif"
    elif data[:4] == b"RIFF" and data[8:12] == b"WEBP":
        mime = "image/webp"
    if mime:
        if len(data) > IMAGE_MAX:
            raise CardError(f"{where}: 画像は {IMAGE_MAX // (1024 * 1024)}MB までにしてください")
        return {"image": f"data:{mime};base64," + base64.b64encode(data).decode("ascii")}
    if len(data) > TEXT_MAX:
        raise CardError(f"{where}: テキストは {TEXT_MAX // 1024}KB までにしてください")
    try:
        text = data.decode("utf-8")
    except UnicodeDecodeError:
        text = None
    if data.lstrip().startswith(b"%PDF-") or (text is not None and text.lstrip("\ufeff\u3000 \t\r\n").startswith("%PDF-")):
        raise CardError(f"{where}: PDF は埋め込めません (画像に書き出すか、URL で付けてください)")
    if text is None:
        raise CardError(f"{where}: UTF-8 のテキストか、画像 (PNG・JPEG・GIF・WebP) にしてください")
    if MARKUP.match(text):
        raise CardError(f"{where}: SVG・HTML などのマークアップは埋め込めません (画像は PNG などに書き出してください)")
    for c in text:
        if (unicodedata.category(c) == "Cc" and c not in TEXT_OK_CONTROLS) or c in BIDI:
            raise CardError(f"{where}: 使えない制御文字があります (U+{ord(c):04X})")
    return {"text": text}


def validate(data, base: Path) -> dict:
    """材料を確かめ、ページに埋め込む形に正規化して返す。違えば、違う所をまとめた CardError。"""
    errors = []

    def check(fn, *args, default=None):
        try:
            return fn(*args)
        except CardError as e:
            errors.append(str(e))
            return default

    if not isinstance(data, dict):
        raise CardError("カード: object ({...}) にしてください")
    required = ("title", "background", "problem", "plan", "choices")
    missing = [k for k in required if k not in data]
    extra = [k for k in data if k not in KEYS]
    if missing:
        errors.append(f"カード: 鍵が足りません: {', '.join(missing)}")
    if extra:
        errors.append(f"カード: 知らない鍵です: {', '.join(ascii(k) for k in extra)}")
    out = {}
    for k, (lo, hi, multi) in TEXTS.items():
        out[k] = "" if k in missing else check(_text, data.get(k, ""), k, lo, hi, multi, default="")
    out["kind"] = data.get("kind", "ask")
    if out["kind"] not in KINDS:
        errors.append(f"kind: {' / '.join(KINDS)} のどれかにしてください")
        out["kind"] = "ask"
    weak_bad = any(e.startswith("weakness:") for e in errors)
    if out["kind"] != "report" and not out["weakness"] and not weak_bad:
        errors.append("weakness: このおすすめの弱いところを 1 字以上書いてください (kind が report のときだけ省けます)")
    out["creative"] = check(_bool, data.get("creative", False), "creative", default=False)

    alts = []
    for i, a in enumerate(check(_list, data.get("alternatives", []), "alternatives", 4, default=[]) or []):
        at = f"alternatives[{i}]"

        def one(a=a, at=at):
            _obj(a, at, ("name", "good", "bad", "pick", "future"), ("name", "good", "bad"))
            entry, bad = {}, []
            for key, lo, hi, multi in (("name", 1, 30, False), ("good", 1, 80, True), ("bad", 1, 80, True), ("future", 0, 120, True)):
                try:
                    entry[key] = _text(a.get(key, ""), f"{at}.{key}", lo, hi, multi)
                except CardError as e:
                    bad.append(str(e))
            try:
                entry["pick"] = _bool(a.get("pick", False), f"{at}.pick")
            except CardError as e:
                bad.append(str(e))
            if bad:
                raise CardError("\n".join(bad))
            if entry["pick"] and any(x["pick"] for x in alts):
                raise CardError(f"{at}.pick: おすすめ (pick: true) の案は 1 つまでです")
            return entry
        entry = check(one)
        if entry:
            alts.append(entry)
    out["alternatives"] = alts
    rationale = []
    for i, r in enumerate(check(_list, data.get("rationale", []), "rationale", 5, default=[]) or []):
        got = check(_text, r, f"rationale[{i}]", 1, 120, True)
        if got is not None:
            rationale.append(got)
    out["rationale"] = rationale
    got_choices = []
    if "choices" not in missing:
        for i, c in enumerate(check(_list, data.get("choices"), "choices", 4, 1, default=[]) or []):
            at = f"choices[{i}]"

            def one(c=c, at=at):
                _obj(c, at, ("label", "note"), ("label",))
                entry, bad = {}, []
                for key, lo, hi, multi in (("label", 1, 20, False), ("note", 0, 80, True)):
                    try:
                        entry[key] = _text(c.get(key, ""), f"{at}.{key}", lo, hi, multi)
                    except CardError as e:
                        bad.append(str(e))
                if bad:
                    raise CardError("\n".join(bad))
                return entry
            entry = check(one)
            if entry:
                got_choices.append(entry)
        if len({c["label"] for c in got_choices}) != len(got_choices):
            errors.append("choices: 同じ名前の選択肢があります")
    out["choices"] = got_choices

    delivs = []
    raw_delivs = check(_list, data.get("deliverables", []), "deliverables", 4, default=[])
    for i, d in enumerate(raw_delivs or []):
        at = f"deliverables[{i}]"

        def one(d=d, at=at):
            _obj(d, at, ("label", "url", "file"), ("label",))
            if ("url" in d) == ("file" in d):
                raise CardError(f"{at}: url か file のどちらか 1 つだけを書いてください")
            entry, bad = {}, []
            try:
                entry["label"] = _text(d["label"], f"{at}.label", 1, 30)
            except CardError as e:
                bad.append(str(e))
            try:
                if "url" in d:
                    entry["url"] = _url(d["url"], f"{at}.url")
                else:
                    entry.update(_file(d["file"], f"{at}.file", base))
            except CardError as e:
                bad.append(str(e))
            if bad:
                raise CardError("\n".join(bad))
            return entry
        entry = check(one)
        if entry:
            delivs.append(entry)
    out["deliverables"] = delivs

    slides = []
    raw_slides = check(_list, data.get("slides", []), "slides", 4, default=[])
    for i, s in enumerate(raw_slides or []):
        at = f"slides[{i}]"
        if s is None:          # そのステップには図を出さない
            slides.append(None)
            continue

        def one(s=s, at=at):
            _obj(s, at, ("caption", "boxes", "arrows", "focus", "marks"), ("caption", "boxes"))
            boxes = [_text(b, f"{at}.boxes[{j}]", 1, 10) for j, b in enumerate(_list(s["boxes"], f"{at}.boxes", 4, 1))]
            n = len(boxes)
            arrows = []
            for j, a in enumerate(_list(s.get("arrows", []), f"{at}.arrows", 6)):
                aw = f"{at}.arrows[{j}]"
                _obj(a, aw, ("from", "to", "label"), ("from", "to"))
                f, t = _index(a["from"], f"{aw}.from", n), _index(a["to"], f"{aw}.to", n)
                if f == t:
                    raise CardError(f"{aw}: from と to が同じ箱です")
                arrows.append({"from": f, "to": t, "label": _text(a.get("label", ""), f"{aw}.label", 0, 8)})
            focus = s.get("focus")
            focus = None if focus is None else _index(focus, f"{at}.focus", n)
            marks = []
            for j, m in enumerate(_list(s.get("marks", []), f"{at}.marks", 4)):
                mw = f"{at}.marks[{j}]"
                _obj(m, mw, ("box", "type"), ("box", "type"))
                if m["type"] not in MARKS:
                    raise CardError(f"{mw}.type: {' / '.join(MARKS)} のどれかにしてください")
                marks.append({"box": _index(m["box"], f"{mw}.box", n), "type": m["type"]})
            return {"caption": _text(s["caption"], f"{at}.caption", 1, 40), "boxes": boxes, "arrows": arrows,
                    "focus": focus, "marks": marks}
        slides.append(check(one))
    out["slides"] = slides
    if errors:
        raise CardError("\n".join(errors))
    return out


def _json_for_script(card: dict) -> str:
    """<script type="application/json"> に入れても閉じられない JSON。"""
    text = json.dumps(card, ensure_ascii=False)
    for c, rep in (("&", "\\u0026"), ("<", "\\u003c"), (">", "\\u003e"), (" ", "\\u2028"), (" ", "\\u2029")):
        text = text.replace(c, rep)
    return text


def to_html(card: dict) -> str:
    template = TEMPLATE.read_text(encoding="utf-8")
    values = {"PAGE_TITLE": html.escape(card["title"]), "CARD_JSON": _json_for_script(card)}
    # 1 回の置き換えで済ませる (値の中の {{...}} を、もう一度置き換えない)
    return re.sub(r"\{\{(PAGE_TITLE|CARD_JSON)\}\}", lambda m: values[m.group(1)], template)


def _md(s: str) -> str:
    """Markdown の 1 行に収める: 改行はすべて空白にし (見出しや選択肢を作らせない)、リンクや HTML になる記号を逃がす。"""
    s = " ".join(part.strip() for part in s.splitlines() if part.strip())
    for c in "\\[]<>":
        s = s.replace(c, "\\" + c)
    return s


BLOCK_START = re.compile(r"\A(?:[#>*+=`~|_-]|\d+[.)])")


def _md_line(s: str) -> str:
    """自分だけで 1 行になる欄: 行の頭の記号で見出し・リスト・コードの囲み・線にならないよう、頭を逃がす。"""
    s = _md(s)
    m = BLOCK_START.match(s)
    if not m:
        return s
    if m.group(0)[0].isdigit():   # 「1.」「2)」: 記号の前に \ を入れる
        return m.group(0)[:-1] + "\\" + m.group(0)[-1] + s[m.end():]
    return "\\" + s


def to_markdown(card: dict) -> str:
    report = card["kind"] == "report"
    L = [f"## {_md(card['title'])}", ""]
    if card["context"]:
        L += [f"_{_md(card['context'])}_", ""]
    L += ["**1 何の件？**", _md_line(card["background"])]
    if card["synopsis"]:
        L += ["", f"ここまでのあらすじ: {_md(card['synopsis'])}"]
    L += ["", f"**2 {'決めること' if card['creative'] else '困っていること'}**", _md_line(card["problem"])]
    if card["alternatives"] or card["rationale"]:
        L += ["", "**3 検討した案と根拠**"]
        picked = any(a["pick"] for a in card["alternatives"]) and not report
        for a in card["alternatives"]:
            badge = (" (おすすめ)" if a["pick"] else " (見送り)") if picked else ""
            L.append(f"- **{_md(a['name'])}**{badge}: よい点 {_md(a['good'])} / 気になる点 {_md(a['bad'])}"
                     + (f" / 選んだ先 {_md(a['future'])}" if a["future"] else ""))
        if card["rationale"]:
            L.append("- 根拠:")
            L += [f"  - {_md(r)}" for r in card["rationale"]]
    L += ["", f"**4 {'成果物' if card['deliverables'] else 'やること'}**", _md_line(card["plan"])]
    if card["outlook"]:
        L.append(f"この先の見通し: {_md(card['outlook'])}")
    for d in card["deliverables"]:
        if "url" in d:
            L.append(f"- [{_md(d['label'])}](<{d['url']}>)")
        elif "text" in d and len(d["text"].rstrip()) <= QUOTE_MAX:   # 短いテキストは、その場で読めるように引用する
            L.append(f"- {_md(d['label'])}:")
            L += ["  > " + _md(line) if line.strip() else "  >" for line in d["text"].rstrip().splitlines()]
        else:
            what = "画像" if "image" in d else f"テキスト {len(d['text'].rstrip())} 字"
            L.append(f"- {_md(d['label'])} ({what}。HTML 版で開けます)")
    L += ["", f"**5 {'返事' if report else '決めてほしいこと'}**"]
    if card["why"]:
        L.append(f"理由: {_md(card['why'])}" if report else f"おすすめは「{_md(card['choices'][0]['label'])}」です。{_md(card['why'])}")
    if card["weakness"]:
        L.append(f"⚠ {'気をつけること' if report else 'このおすすめの弱いところ'}: {_md(card['weakness'])}")
    for i, c in enumerate(card["choices"], 1):
        rec = " (おすすめ)" if i == 1 and not report else ""
        L.append(f"{i}. **{_md(c['label'])}**{rec}" + (f": {_md(c['note'])}" if c["note"] else ""))
    if card["author"]:
        L += ["", f"書いた: {_md(card['author'])}"]
    return "\n".join(L) + "\n"


def load(path: str) -> tuple:
    p = Path(path)
    raw = _read_regular(p, CARD_MAX, "材料のファイル")
    if len(raw) > CARD_MAX:
        raise CardError(f"材料のファイルは {CARD_MAX // 1024}KB までにしてください")

    def no_dup(pairs):
        keys = [k for k, _ in pairs]
        if len(keys) != len(set(keys)):
            raise CardError("同じ鍵が 2 回あります: " + ", ".join(sorted(ascii(k) for k in {k for k in keys if keys.count(k) > 1})))
        return dict(pairs)

    def no_constant(c):
        raise CardError(f"{c} は使えません")
    try:
        data = json.loads(raw.decode("utf-8-sig"), object_pairs_hook=no_dup, parse_constant=no_constant)
    except UnicodeDecodeError:
        raise CardError("材料のファイルは UTF-8 にしてください") from None
    except json.JSONDecodeError as e:
        raise CardError(f"JSON として読めません ({e.msg}、{e.lineno} 行目)") from None
    except RecursionError:
        raise CardError("JSON の入れ子が深すぎます") from None
    return data, p.resolve().parent


def _write(path: str, text: str) -> None:
    parent = Path(path).resolve().parent
    if not parent.is_dir():
        raise CardError(f"書き出す先のディレクトリがありません: {parent}")
    try:
        Path(path).write_text(text, encoding="utf-8")
    except OSError as e:
        raise CardError(f"書き出せません ({e.strerror})") from None


def main(argv=None) -> int:
    ap = argparse.ArgumentParser(description="判断カードの材料 (JSON) を確かめ、HTML か Markdown にする")
    ap.add_argument("card", help="カードの材料 (JSON のファイル)")
    ap.add_argument("--html", metavar="OUT", help="図つきの 1 枚の HTML を書く")
    ap.add_argument("--md", metavar="OUT", help="Markdown をファイルに書く")
    ap.add_argument("--markdown", action="store_true", help="Markdown を標準出力に出す")
    ap.add_argument("--check", action="store_true", help="確かめるだけ")
    args = ap.parse_args(argv)
    if not (args.html or args.md or args.markdown or args.check):
        ap.error("--html・--md・--markdown・--check のどれかを付けてください")
    try:
        data, base = load(args.card)
        card = validate(data, base)
        page = to_html(card) if args.html else None
        md = to_markdown(card) if (args.md or args.markdown) else None
        for out in (args.html, args.md):   # 書き出す先を先に確かめる (片方だけ書かれるのを防ぐ)
            if out and not Path(out).resolve().parent.is_dir():
                raise CardError(f"書き出す先のディレクトリがありません: {Path(out).resolve().parent}")
            if out and Path(out).is_dir():
                raise CardError(f"書き出す先がディレクトリです: {out}")
        if args.html:
            _write(args.html, page)
        if args.md:
            _write(args.md, md)
    except CardError as e:
        for line in str(e).splitlines():
            print(f"エラー: {line}", file=sys.stderr)
        return 2
    if args.html:
        print(f"書きました: {args.html}", file=sys.stderr)
    if args.md:
        print(f"書きました: {args.md}", file=sys.stderr)
    if args.markdown:
        sys.stdout.write(md)
    if args.check and not (args.html or args.md or args.markdown):
        print("形は正しいです", file=sys.stderr)
    return 0


if __name__ == "__main__":
    sys.exit(main())
