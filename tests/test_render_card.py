"""判断カード (decision-card) の render_card.py を、仕様 (SKILL.md・references/schema.md) から反証しに行くテスト。

実装は間違っている前提で書いている。落ちるテストは、そのまま欠陥の報告として残す。
- 実行: cd <スキル> && /usr/bin/python3 -B -m unittest tests.test_render_card -v
- 標準ライブラリだけ。ファイルはすべて一時ディレクトリに作る (スキルのフォルダーには書かない)。
- 本物のブラウザの確かめは、ヘッドレスの Google Chrome と node がある時だけ動く
  (同じディレクトリの browser_support.py を使う。Chrome か node が無ければ skip)。
"""
from __future__ import annotations

import base64
import collections
import contextlib
import html
import importlib.util
import io
import json
import os
import re
import shutil
import struct
import subprocess
import sys
import tempfile
import unittest
import zlib
from pathlib import Path

SKILL = Path(__file__).resolve().parent.parent
SCRIPT = SKILL / "scripts" / "render_card.py"
EXAMPLE = SKILL / "assets" / "example.card.json"
BROWSER_SUPPORT = Path(__file__).resolve().with_name("browser_support.py")
PY = sys.executable


def _load(name, path):
    spec = importlib.util.spec_from_file_location(name, str(path))
    mod = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(mod)
    return mod


sys.dont_write_bytecode = True
rc = _load("render_card_under_test", SCRIPT)

TEXT_MAX = 256 * 1024
IMAGE_MAX = 5 * 1024 * 1024
CARD_MAX = 64 * 1024


# ---------------------------------------------------------------- 材料を作る道具

def base_card(**over):
    """仕様で必須の鍵だけを持つ、正しいカード。"""
    card = {"title": "どうしますか？", "background": "背景です。", "problem": "困りごとです。",
            "plan": "作ったものです。", "weakness": "弱いところです。", "choices": [{"label": "A する"}]}
    card.update(over)
    return card


def alt(**kw):
    a = {"name": "案", "good": "よい", "bad": "わるい"}
    a.update(kw)
    return a


def slide(**kw):
    s = {"caption": "図", "boxes": ["一", "二", "三", "四"]}
    s.update(kw)
    return s


def png_bytes(w=1, h=1):
    def chunk(t, d):
        return struct.pack(">I", len(d)) + t + d + struct.pack(">I", zlib.crc32(t + d) & 0xFFFFFFFF)
    raw = b"".join(b"\x00" + b"\xff\x00\x00" * w for _ in range(h))
    return (b"\x89PNG\r\n\x1a\n" + chunk(b"IHDR", struct.pack(">IIBBBBB", w, h, 8, 2, 0, 0, 0))
            + chunk(b"IDAT", zlib.compress(raw)) + chunk(b"IEND", b""))


IMAGE_MAGIC = {
    "png": b"\x89PNG\r\n\x1a\n",
    "jpeg": b"\xff\xd8\xff\xe0",
    "gif87": b"GIF87a",
    "gif89": b"GIF89a",
    "webp": b"RIFF\x24\x00\x00\x00WEBPVP8 ",
}
IMAGE_MIME = {"png": "image/png", "jpeg": "image/jpeg", "gif87": "image/gif", "gif89": "image/gif", "webp": "image/webp"}


class Base(unittest.TestCase):
    def setUp(self):
        self.tmp = Path(tempfile.mkdtemp(prefix="dcard-test-"))
        self.addCleanup(shutil.rmtree, self.tmp, True)
        self._n = 0

    # 材料をファイルに書いて main() を (同じプロセスで) 呼ぶ
    def write_card(self, card, name="card.json", where=None):
        where = where or self.tmp
        where.mkdir(parents=True, exist_ok=True)
        p = where / name
        if isinstance(card, (bytes, bytearray)):
            p.write_bytes(card)
        elif isinstance(card, str):
            p.write_text(card, encoding="utf-8")
        else:
            p.write_text(json.dumps(card, ensure_ascii=False), encoding="utf-8")
        return p

    def run_main(self, card, *args, name="card.json"):
        path = self.write_card(card, name=name)
        out, err = io.StringIO(), io.StringIO()
        with contextlib.redirect_stdout(out), contextlib.redirect_stderr(err):
            try:
                code = rc.main([str(path), *args])
            except SystemExit as e:  # argparse
                code = e.code
        return code, out.getvalue(), err.getvalue()

    def html_target(self):
        self._n += 1
        return self.tmp / f"out-{self._n}.html"

    def assertRefused(self, card, field, msg=None, exact=True):
        """終了コード 2・その項目の名前が出る・標準出力は空・--html と --md のファイルは作られない。"""
        target = self.html_target()
        md_target = target.with_suffix(".md")
        code, out, err = self.run_main(card, "--html", str(target), "--md", str(md_target), "--markdown")
        label = msg or f"{field} が断られるはず"
        self.assertEqual(code, 2, f"{label}: 終了コードが 2 でない ({code})。stderr={err!r}")
        if exact:
            self.assertIn(f"エラー: {field}", err, f"{label}: 項目の名前がエラーに無い: {err!r}")
        else:
            self.assertIn(field, err, f"{label}: 項目の名前がエラーに無い: {err!r}")
        self.assertEqual(out, "", f"{label}: 断ったのに標準出力に書いた")
        self.assertFalse(target.exists(), f"{label}: 断ったのに --html のファイルを作った")
        self.assertFalse(md_target.exists(), f"{label}: 断ったのに --md のファイルを作った")
        for line in err.splitlines():
            self.assertTrue(line.startswith("エラー: "), f"{label}: エラーの行の形が違う: {line!r}")
        return err

    def assertAccepted(self, card, msg=None):
        target = self.html_target()
        code, out, err = self.run_main(card, "--html", str(target))
        self.assertEqual(code, 0, f"{msg or '通るはず'}: {err!r}")
        self.assertTrue(target.exists())
        return rc.validate(card, self.tmp)

    def cli(self, *args, cwd=None, timeout=15, env=None):
        try:
            r = subprocess.run([PY, "-B", str(SCRIPT), *map(str, args)], capture_output=True, timeout=timeout,
                               cwd=str(cwd or self.tmp), env=env)
        except subprocess.TimeoutExpired:
            self.fail(f"render_card.py が {timeout} 秒たっても終わらない (止まった): {args}")
        return r.returncode, r.stdout.decode("utf-8", "replace"), r.stderr.decode("utf-8", "replace")


# ================================================================ 1. 材料の確かめ (schema.md)

TOP_TEXTS = {  # 鍵: (下限, 上限)  schema.md の表どおり
    "title": (1, 80), "context": (0, 40), "author": (0, 60), "background": (1, 200), "synopsis": (0, 300),
    "problem": (1, 200), "plan": (1, 200), "outlook": (0, 120), "why": (0, 100), "weakness": (0, 160),
}
SINGLE_LINE_TOP = ("title", "context", "author")
MULTI_LINE_TOP = ("background", "synopsis", "problem", "plan", "outlook", "why", "weakness")

NESTED_TEXTS = [  # (エラーに出るはずの項目, 下限, 上限, 値から材料を作る)
    ("alternatives[0].name", 1, 30, lambda v: base_card(alternatives=[alt(name=v)])),
    ("alternatives[0].good", 1, 80, lambda v: base_card(alternatives=[alt(good=v)])),
    ("alternatives[0].bad", 1, 80, lambda v: base_card(alternatives=[alt(bad=v)])),
    ("alternatives[0].future", 0, 120, lambda v: base_card(alternatives=[alt(future=v)])),
    ("rationale[0]", 1, 120, lambda v: base_card(rationale=[v])),
    ("choices[0].label", 1, 20, lambda v: base_card(choices=[{"label": v}])),
    ("choices[0].note", 0, 80, lambda v: base_card(choices=[{"label": "A", "note": v}])),
    ("deliverables[0].label", 1, 30, lambda v: base_card(deliverables=[{"label": v, "url": "https://example.com/"}])),
    ("slides[0].caption", 1, 40, lambda v: base_card(slides=[slide(caption=v)])),
    ("slides[0].boxes[0]", 1, 10, lambda v: base_card(slides=[slide(boxes=[v])])),
    ("slides[0].arrows[0].label", 0, 8,
     lambda v: base_card(slides=[slide(arrows=[{"from": 0, "to": 1, "label": v}])])),
]
NESTED_MULTI = {"alternatives[0].good", "alternatives[0].bad", "alternatives[0].future", "rationale[0]",
                "choices[0].note"}


class TestLengths(Base):
    def test_top_level_text_max_passes_and_plus_one_refused(self):
        for key, (lo, hi) in TOP_TEXTS.items():
            with self.subTest(key=key, n=hi):
                card = self.assertAccepted(base_card(**{key: "あ" * hi}))
                self.assertEqual(card[key], "あ" * hi)
            with self.subTest(key=key, n=hi + 1):
                self.assertRefused(base_card(**{key: "あ" * (hi + 1)}), key)

    def test_top_level_required_empty_and_blank_refused_optional_empty_passes(self):
        for key, (lo, hi) in TOP_TEXTS.items():
            for blank in ("", "   ", "\n\n", "　"):
                with self.subTest(key=key, value=blank):
                    if key == "weakness":
                        continue  # weakness は kind で決まる (別のテスト)
                    if lo == 1:
                        self.assertRefused(base_card(**{key: blank}), key)
                    else:
                        self.assertEqual(self.assertAccepted(base_card(**{key: blank}))[key], "")

    def test_length_counted_after_stripping_surrounding_whitespace(self):
        for key, (lo, hi) in TOP_TEXTS.items():
            with self.subTest(key=key):
                card = self.assertAccepted(base_card(**{key: "  \n " + "x" * hi + " 　\n"}))
                self.assertEqual(card[key], "x" * hi, "前後の空白は除いて保存する")

    def test_nested_text_boundaries(self):
        for field, lo, hi, make in NESTED_TEXTS:
            with self.subTest(field=field, n=hi):
                self.assertAccepted(make("い" * hi))
            with self.subTest(field=field, n=hi + 1):
                self.assertRefused(make("い" * (hi + 1)), field)
            if lo == 1:
                for blank in ("", "  ", "\n"):
                    with self.subTest(field=field, value=blank):
                        self.assertRefused(make(blank), field)
            else:
                with self.subTest(field=field, value=""):
                    self.assertAccepted(make(""))

    def test_url_length_boundary(self):
        head = "https://example.com/"
        ok = head + "a" * (300 - len(head))
        self.assertEqual(len(ok), 300)
        self.assertAccepted(base_card(deliverables=[{"label": "L", "url": ok}]))
        self.assertRefused(base_card(deliverables=[{"label": "L", "url": ok + "b"}]), "deliverables[0].url")

    def test_counted_by_code_points_not_utf16(self):
        # 「字」は見た目の 1 字。サロゲートペアの文字 (𠮷) も 1 字として数える
        self.assertAccepted(base_card(title="𠮷" * 80))
        self.assertRefused(base_card(title="𠮷" * 81), "title")


class TestCounts(Base):
    CASES = [  # (項目, 下限, 上限, 個数から材料を作る)
        ("alternatives", 0, 4, lambda n: base_card(alternatives=[alt(name=f"案{i}") for i in range(n)])),
        ("rationale", 0, 5, lambda n: base_card(rationale=[f"根拠{i}" for i in range(n)])),
        ("choices", 1, 4, lambda n: base_card(choices=[{"label": f"選{i}"} for i in range(n)])),
        ("deliverables", 0, 4,
         lambda n: base_card(deliverables=[{"label": f"L{i}", "url": f"https://example.com/{i}"} for i in range(n)])),
        ("slides", 0, 4, lambda n: base_card(slides=[slide() for _ in range(n)])),
        ("slides[0].boxes", 1, 4, lambda n: base_card(slides=[slide(boxes=[f"箱{i}" for i in range(n)])])),
        ("slides[0].arrows", 0, 6,
         lambda n: base_card(slides=[slide(arrows=[{"from": i % 3, "to": i % 3 + 1} for i in range(n)])])),
        ("slides[0].marks", 0, 4, lambda n: base_card(slides=[slide(marks=[{"box": i % 4, "type": "ok"} for i in range(n)])])),
    ]

    def test_list_size_boundaries(self):
        for field, lo, hi, make in self.CASES:
            with self.subTest(field=field, n=hi):
                self.assertAccepted(make(hi))
            with self.subTest(field=field, n=hi + 1):
                self.assertRefused(make(hi + 1), field)
            with self.subTest(field=field, n=lo):
                self.assertAccepted(make(lo))
            if lo > 0:
                with self.subTest(field=field, n=lo - 1):
                    self.assertRefused(make(lo - 1), field)


class TestRequiredAndUnknownKeys(Base):
    def test_missing_required_top_level_keys(self):
        for key in ("title", "background", "problem", "plan", "choices"):
            with self.subTest(key=key):
                card = base_card()
                del card[key]
                self.assertRefused(card, key, exact=False)

    def test_missing_required_nested_keys(self):
        cases = [
            ("name", base_card(alternatives=[{"good": "g", "bad": "b"}])),
            ("good", base_card(alternatives=[{"name": "n", "bad": "b"}])),
            ("bad", base_card(alternatives=[{"name": "n", "good": "g"}])),
            ("label", base_card(choices=[{"note": "n"}])),
            ("label", base_card(deliverables=[{"url": "https://example.com/"}])),
            ("caption", base_card(slides=[{"boxes": ["a"]}])),
            ("boxes", base_card(slides=[{"caption": "c"}])),
            ("from", base_card(slides=[slide(arrows=[{"to": 1}])])),
            ("to", base_card(slides=[slide(arrows=[{"from": 0}])])),
            ("box", base_card(slides=[slide(marks=[{"type": "ok"}])])),
            ("type", base_card(slides=[slide(marks=[{"box": 0}])])),
        ]
        for key, card in cases:
            with self.subTest(key=key, card=card):
                self.assertRefused(card, key, exact=False)

    def test_unknown_keys_refused_at_every_level(self):
        cases = [
            ("カード", base_card(color="red")),
            ("alternatives[0]", base_card(alternatives=[alt(score=1)])),
            ("choices[0]", base_card(choices=[{"label": "A", "url": "https://example.com/"}])),
            ("deliverables[0]", base_card(deliverables=[{"label": "L", "url": "https://example.com/", "html": "<b>"}])),
            ("slides[0]", base_card(slides=[slide(svg="<svg/>")])),
            ("slides[0].arrows[0]", base_card(slides=[slide(arrows=[{"from": 0, "to": 1, "style": "x"}])])),
            ("slides[0].marks[0]", base_card(slides=[slide(marks=[{"box": 0, "type": "ok", "text": "x"}])])),
        ]
        for where, card in cases:
            with self.subTest(where=where):
                self.assertRefused(card, where)

    def test_misspelled_key_is_unknown_not_silently_ignored(self):
        self.assertRefused(base_card(Title="x"), "Title", exact=False)
        self.assertRefused(base_card(weaknes="x"), "weaknes", exact=False)


class TestTypes(Base):
    NOT_STRINGS = [1, 0, 1.5, True, False, None, [], ["x"], {}, {"a": "b"}]

    def test_text_fields_must_be_strings(self):
        for key in TOP_TEXTS:
            for v in self.NOT_STRINGS:
                with self.subTest(key=key, value=v):
                    self.assertRefused(base_card(**{key: v}), key)

    def test_nested_text_fields_must_be_strings(self):
        for field, lo, hi, make in NESTED_TEXTS:
            for v in (1, True, None, ["x"], {"x": 1}):
                with self.subTest(field=field, value=v):
                    self.assertRefused(make(v), field)

    def test_url_and_file_must_be_strings(self):
        for v in (1, None, True, ["https://example.com/"]):
            with self.subTest(value=v):
                self.assertRefused(base_card(deliverables=[{"label": "L", "url": v}]), "deliverables[0].url")
                self.assertRefused(base_card(deliverables=[{"label": "L", "file": v}]), "deliverables[0].file")

    def test_booleans_are_real_booleans(self):
        for v in (1, 0, "true", "false", None, [], 1.0):
            with self.subTest(field="creative", value=v):
                self.assertRefused(base_card(creative=v), "creative")
            with self.subTest(field="pick", value=v):
                self.assertRefused(base_card(alternatives=[alt(pick=v)]), "alternatives[0].pick")
        self.assertTrue(self.assertAccepted(base_card(creative=True))["creative"])
        self.assertFalse(self.assertAccepted(base_card(creative=False))["creative"])
        self.assertFalse(self.assertAccepted(base_card())["creative"], "creative の既定は false")

    def test_kind_values(self):
        for k in ("ask", "confirm", "report"):
            with self.subTest(kind=k):
                self.assertEqual(self.assertAccepted(base_card(kind=k))["kind"], k)
        self.assertEqual(self.assertAccepted(base_card())["kind"], "ask", "kind の既定は ask")
        for v in ("ASK", "ask ", " ask", "", "decide", None, 1, True, ["ask"], {"ask": 1}):
            with self.subTest(kind=v):
                self.assertRefused(base_card(kind=v), "kind")

    def test_lists_must_be_arrays(self):
        for key in ("alternatives", "rationale", "deliverables", "slides", "choices"):
            for v in (None, {}, "x", 1, True):
                with self.subTest(key=key, value=v):
                    self.assertRefused(base_card(**{key: v}), key)

    def test_list_items_must_be_objects(self):
        for key, v in (("alternatives", ["案"]), ("choices", ["A"]), ("deliverables", ["https://example.com/"]),
                       ("slides", [["a"]])):
            with self.subTest(key=key):
                self.assertRefused(base_card(**{key: v}), f"{key}[0]")

    def test_top_level_must_be_an_object(self):
        for v in ([], [base_card()], "card", 1, None, True):
            with self.subTest(value=v):
                self.assertRefused(json.dumps(v, ensure_ascii=False), "カード")

    def test_indices_bool_float_string_null_refused(self):
        for v in (True, False, 0.0, 1.0, "0", "1", None, [0], -1, 4, 10**30):
            with self.subTest(field="from", value=v):
                self.assertRefused(base_card(slides=[slide(arrows=[{"from": v, "to": 2}])]), "slides[0].arrows[0].from")
            with self.subTest(field="to", value=v):
                self.assertRefused(base_card(slides=[slide(arrows=[{"from": 2, "to": v}])]), "slides[0].arrows[0].to")
            with self.subTest(field="box", value=v):
                self.assertRefused(base_card(slides=[slide(marks=[{"box": v, "type": "ok"}])]), "slides[0].marks[0].box")
            if v is not None:
                with self.subTest(field="focus", value=v):
                    self.assertRefused(base_card(slides=[slide(focus=v)]), "slides[0].focus")


class TestCharacters(Base):
    BAD = ["\t", "\r", "\x00", "\x1b", "\x07", "\x7f", "\x85", "​", "‍", "‎", "‮", "⁦",
           "﻿", "­", " ", " ", "\U000e0001"]

    def test_control_and_format_chars_refused_in_top_level_text(self):
        for key in TOP_TEXTS:
            for c in self.BAD:
                with self.subTest(key=key, char=f"U+{ord(c):04X}"):
                    self.assertRefused(base_card(**{key: f"前{c}後"}), key)

    def test_control_chars_refused_even_at_the_edges(self):
        # 前後の空白を除く前に確かめる (末尾の \t や \r も断る)
        for c in ("\t", "\r", "\x0b", "\x0c", "\x1c", "\x85"):
            with self.subTest(char=f"U+{ord(c):04X}"):
                self.assertRefused(base_card(title="問い？" + c), "title")

    def test_control_and_format_chars_refused_in_nested_text(self):
        for field, lo, hi, make in NESTED_TEXTS:
            for c in ("\t", "\x1b", "‮", " ", "﻿"):
                with self.subTest(field=field, char=f"U+{ord(c):04X}"):
                    self.assertRefused(make("a" + c + "b"), field)

    def test_control_chars_refused_in_url_and_file(self):
        for c in ("\t", "\x00", "‮", " "):
            with self.subTest(char=f"U+{ord(c):04X}"):
                self.assertRefused(base_card(deliverables=[{"label": "L", "url": "https://example.com/" + c}]),
                                   "deliverables[0].url")
                self.assertRefused(base_card(deliverables=[{"label": "L", "file": "a" + c + ".txt"}]),
                                   "deliverables[0].file")

    def test_lone_surrogate_from_json_escape_refused(self):
        raw = json.dumps(base_card(title="X"), ensure_ascii=True).replace('"X"', '"a\\ud800b"')
        self.assertRefused(raw, "title")

    def test_single_line_fields_refuse_internal_newline(self):
        for key in SINGLE_LINE_TOP:
            with self.subTest(field=key):
                self.assertRefused(base_card(**{key: "前\n後"}), key)
        for field, lo, hi, make in NESTED_TEXTS:
            if field in NESTED_MULTI:
                continue
            with self.subTest(field=field):
                self.assertRefused(make("前\n後"), field)
        # url は空白でも断るので、改行の決まりの確かめにはならない (念のため)
        self.assertRefused(base_card(deliverables=[{"label": "L", "url": "https://example.com/a\nb"}]),
                           "deliverables[0].url")

    def test_single_line_fields_strip_surrounding_newlines(self):
        for key in SINGLE_LINE_TOP:
            with self.subTest(field=key):
                self.assertEqual(self.assertAccepted(base_card(**{key: "\n\n値\n"}))[key], "値")
        card = self.assertAccepted(base_card(
            alternatives=[alt(name="\n案\n")], choices=[{"label": "\nA\n"}],
            deliverables=[{"label": "\nL\n", "url": "\nhttps://example.com/\n"}],
            slides=[slide(caption="\n図\n", boxes=["\n箱\n", "b"], arrows=[{"from": 0, "to": 1, "label": "\n矢\n"}])]))
        self.assertEqual((card["alternatives"][0]["name"], card["choices"][0]["label"], card["deliverables"][0]["label"],
                          card["deliverables"][0]["url"], card["slides"][0]["caption"], card["slides"][0]["boxes"][0],
                          card["slides"][0]["arrows"][0]["label"]),
                         ("案", "A", "L", "https://example.com/", "図", "箱", "矢"))

    def test_multi_line_fields_keep_newline(self):
        for key in MULTI_LINE_TOP:
            with self.subTest(field=key):
                self.assertEqual(self.assertAccepted(base_card(**{key: "\n一\n\n二\n"}))[key], "一\n\n二")
        for field, lo, hi, make in NESTED_TEXTS:
            if field not in NESTED_MULTI:
                continue
            with self.subTest(field=field):
                self.assertAccepted(make("一\n二"))
        card = self.assertAccepted(base_card(alternatives=[alt(good="g\n1", bad="b\n2", future="f\n3")],
                                             rationale=["r\n4"], choices=[{"label": "A", "note": "n\n5"}]))
        self.assertEqual(card["alternatives"][0]["future"], "f\n3")
        self.assertEqual(card["rationale"][0], "r\n4")
        self.assertEqual(card["choices"][0]["note"], "n\n5")

    def test_ordinary_unicode_allowed(self):
        # 絵文字 (異体字セレクタつき)・結合文字・全角は通す
        self.assertAccepted(base_card(title="✔️ 進めますか？", background="が ＡＢＣ 😀"))


class TestRulesAcrossFields(Base):
    def test_pick_at_most_one(self):
        self.assertAccepted(base_card(alternatives=[alt(name="a"), alt(name="b")]))
        self.assertAccepted(base_card(alternatives=[alt(name="a", pick=True), alt(name="b", pick=False)]))
        self.assertRefused(base_card(alternatives=[alt(name="a", pick=True), alt(name="b", pick=True)]),
                           "alternatives[1].pick")
        self.assertRefused(base_card(alternatives=[alt(name="a"), alt(name="b", pick=True), alt(name="c", pick=True),
                                                   alt(name="d")]), "alternatives[2].pick")

    def test_weakness_required_unless_report(self):
        for kind in (None, "ask", "confirm"):
            for w in (None, "", "  ", "\n"):
                with self.subTest(kind=kind, weakness=w):
                    card = base_card()
                    if kind:
                        card["kind"] = kind
                    if w is None:
                        del card["weakness"]
                    else:
                        card["weakness"] = w
                    self.assertRefused(card, "weakness")
        card = base_card(kind="report")
        del card["weakness"]
        self.assertEqual(self.assertAccepted(card)["weakness"], "")
        self.assertAccepted(base_card(kind="report", weakness=""))
        self.assertAccepted(base_card(kind="report", weakness="報告でも書いてよい"))

    def test_duplicate_choice_labels_refused(self):
        self.assertRefused(base_card(choices=[{"label": "A"}, {"label": "A"}]), "choices")
        self.assertRefused(base_card(choices=[{"label": "A"}, {"label": "B"}, {"label": " A "}]), "choices",
                           msg="前後の空白を除くと同じ名前")
        self.assertRefused(base_card(choices=[{"label": "A", "note": "x"}, {"label": "A", "note": "y"}]), "choices")
        self.assertAccepted(base_card(choices=[{"label": "A"}, {"label": "a"}, {"label": "Ａ"}]))

    def test_deliverable_needs_exactly_one_of_url_or_file(self):
        self.assertRefused(base_card(deliverables=[{"label": "L"}]), "deliverables[0]")
        self.write_text("n.txt", "x")
        self.assertRefused(base_card(deliverables=[{"label": "L", "url": "https://example.com/", "file": "n.txt"}]),
                           "deliverables[0]")

    def write_text(self, name, text):
        (self.tmp / name).write_text(text, encoding="utf-8")


class TestCardFile(Base):
    def test_64kb_boundary(self):
        body = json.dumps(base_card(), ensure_ascii=False).encode("utf-8")
        exact = body + b" " * (CARD_MAX - len(body))
        self.assertEqual(len(exact), CARD_MAX)
        code, out, err = self.run_main(exact, "--check")
        self.assertEqual(code, 0, err)
        over = exact + b" "
        code, out, err = self.run_main(over, "--check")
        self.assertEqual(code, 2, "64KB を 1 バイトでも超えたら断る")
        self.assertIn("64KB", err)
        target = self.html_target()
        code, out, err = self.run_main(over, "--html", str(target), "--markdown")
        self.assertEqual((code, out), (2, ""))
        self.assertFalse(target.exists())

    def test_invalid_utf8_refused(self):
        for raw in (b'{"title": "\xff", "background": "b"}', b"\xef\xbb", "{\"title\": \"é\"}".encode("latin-1"),
                    '{"title":"x"}'.encode("utf-16")):
            with self.subTest(raw=raw[:20]):
                code, out, err = self.run_main(raw, "--check")
                self.assertEqual(code, 2, err)
                self.assertNotIn("Traceback", err)

    def test_duplicate_keys_refused_top_and_nested(self):
        top = '{"title": "a", "title": "b", "background": "b", "problem": "p", "plan": "x", "weakness": "w", ' \
              '"choices": [{"label": "A"}]}'
        nested = '{"title": "a", "background": "b", "problem": "p", "plan": "x", "weakness": "w", ' \
                 '"choices": [{"label": "A", "label": "B"}]}'
        deep = json.dumps(base_card(slides=[slide(arrows=[{"from": 0, "to": 1}])]), ensure_ascii=False) \
            .replace('"from": 0', '"from": 0, "from": 2')
        for raw, key in ((top, "title"), (nested, "label"), (deep, "from")):
            with self.subTest(key=key):
                target = self.html_target()
                code, out, err = self.run_main(raw, "--html", str(target))
                self.assertEqual(code, 2, err)
                self.assertIn(key, err)
                self.assertFalse(target.exists())

    def test_nan_and_infinity_refused(self):
        for lit in ("NaN", "Infinity", "-Infinity"):
            with self.subTest(lit=lit):
                raw = json.dumps(base_card(slides=[slide(focus=0)]), ensure_ascii=False).replace('"focus": 0',
                                                                                              f'"focus": {lit}')
                code, out, err = self.run_main(raw, "--check")
                self.assertEqual(code, 2, err)
                self.assertIn(lit, err)

    def test_huge_float_is_not_an_index(self):
        raw = json.dumps(base_card(slides=[slide(focus=0)]), ensure_ascii=False).replace('"focus": 0', '"focus": 1e999')
        code, out, err = self.run_main(raw, "--check")
        self.assertEqual(code, 2, err)

    def test_broken_json_refused_with_exit_2(self):
        for raw in ("", "{", '{"title": }', "{'title': 'x'}", '{"title": "x",}', "//x\n{}"):
            with self.subTest(raw=raw):
                code, out, err = self.run_main(raw, "--check")
                self.assertEqual(code, 2, err)

    def test_missing_card_and_directory_card_exit_2(self):
        code, out, err = self.cli(self.tmp / "nope.json", "--check")
        self.assertEqual(code, 2, err)
        self.assertNotIn("Traceback", err)
        code, out, err = self.cli(self.tmp, "--check")
        self.assertEqual(code, 2, err)
        self.assertNotIn("Traceback", err)

    def test_deeply_nested_json_is_a_clean_refusal(self):
        # 64KB に収まる深い入れ子。形が違うのだから、終了コード 2 で項目を返すはず (Traceback で落ちない)
        for opener, closer in (("[", "]"), ('{"a":', "}")):
            with self.subTest(kind=opener):
                depth = 20000 if opener == "[" else 9000
                raw = '{"title": ' + opener * depth + "1" + closer * depth + "}"
                self.assertLessEqual(len(raw.encode()), CARD_MAX)
                p = self.write_card(raw)
                target = self.tmp / "deep.html"
                code, out, err = self.cli(p, "--html", target)
                self.assertNotIn("Traceback", err, "深い入れ子で例外のまま落ちた")
                self.assertEqual(code, 2, err[-300:])
                self.assertFalse(target.exists())

    def test_fifo_as_card_path_does_not_hang(self):
        fifo = self.tmp / "card.json"
        os.mkfifo(str(fifo))
        code, out, err = self.cli(fifo, "--check", timeout=8)
        self.assertEqual(code, 2, err)

    def test_utf8_bom_accepted(self):
        raw = b"\xef\xbb\xbf" + json.dumps(base_card(), ensure_ascii=False).encode("utf-8")
        code, out, err = self.run_main(raw, "--check")
        self.assertEqual(code, 0, err)

    def test_device_as_card_path_refused_quickly(self):
        for dev in ("/dev/zero", "/dev/null"):
            with self.subTest(dev=dev):
                code, out, err = self.cli(dev, "--check", timeout=8)
                self.assertEqual(code, 2, err)
                self.assertNotIn("Traceback", err)

    def test_card_symlink_to_regular_file_is_read(self):
        real = self.write_card(base_card(), name="real.json")
        os.symlink(str(real), str(self.tmp / "link.json"))
        code, out, err = self.cli(self.tmp / "link.json", "--check")
        self.assertEqual(code, 0, err)

    def errors_collected_card(self):
        return base_card(
            title="t" * 81, kind="decide", creative="yes", context=1,
            alternatives=[alt(name="n" * 31), alt(good="g" * 81)],
            rationale=["r" * 121, "ok", ""],
            choices=[{"label": "c" * 21}, {"label": "B", "note": "n" * 81}],
            deliverables=[{"label": "L", "url": "http://example.com/"}, {"label": "M", "file": "nope.txt"}],
            slides=[slide(caption="c" * 41), None, slide(focus=9)],
        )

    EXPECTED_PATHS = {
        "top": ["title", "kind", "creative", "context"],
        "alternatives": ["alternatives[0].name", "alternatives[1].good"],
        "rationale": ["rationale[0]", "rationale[2]"],
        "choices": ["choices[0].label", "choices[1].note"],
        "deliverables": ["deliverables[0].url", "deliverables[1].file"],
        "slides": ["slides[0].caption", "slides[2].focus"],
    }

    def test_errors_are_collected_one_line_each(self):
        # 仕様の改訂 4: 誤りはまとめて、1 つにつき「エラー: <パス>: …」を 1 行ずつ。終了コード 2。何も書かない
        target, md_target = self.tmp / "e.html", self.tmp / "e.md"
        code, out, err = self.run_main(self.errors_collected_card(), "--html", str(target), "--md", str(md_target))
        self.assertEqual(code, 2)
        self.assertFalse(target.exists())
        self.assertFalse(md_target.exists())
        lines = err.splitlines()
        for line in lines:
            self.assertTrue(line.startswith("エラー: "), line)
        for group, paths in self.EXPECTED_PATHS.items():
            for path in paths:
                with self.subTest(group=group, path=path):
                    self.assertTrue(any(ln.startswith(f"エラー: {path}:") for ln in lines),
                                    f"{path} の誤りが返っていない: {lines}")

    def test_weakness_problem_reported_once(self):
        # 長すぎる weakness は「長すぎる」の 1 行だけ (「1 字以上」を重ねて出さない)
        code, out, err = self.run_main(base_card(weakness="w" * 161), "--check")
        self.assertEqual(code, 2)
        self.assertEqual(len([ln for ln in err.splitlines() if ln.startswith("エラー: weakness")]), 1, err)

    def test_key_names_cannot_break_error_lines(self):
        # 鍵の名前に改行や端末の制御があっても、エラーは「エラー: 」で始まる 1 行のまま
        for raw in ('{"title": "t", "background": "b", "problem": "p", "plan": "x", "weakness": "w", '
                    '"choices": [{"label": "A"}], "a\\nエラー: 偽": 1}',
                    '{"title": "t", "background": "b", "problem": "p", "plan": "x", "weakness": "w", '
                    '"choices": [{"label": "A", "\\u001b[2Jx\\ny": 1}]}',
                    '{"title": "t", "background": "b", "problem": "p", "plan": "x", "weakness": "w", '
                    '"choices": [{"label": "A"}], "k\\nz": 1, "k\\nz": 2}'):
            with self.subTest(raw=raw[-40:]):
                code, out, err = self.run_main(raw, "--check")
                self.assertEqual(code, 2)
                lines = err.splitlines()
                self.assertEqual(len(lines), 1, lines)
                self.assertTrue(lines[0].startswith("エラー: "), lines)
                self.assertNotIn("\x1b", err)

    def test_card_path_with_nul_refused(self):
        code, out, err = self.run_main(base_card(), "--check")      # 材料を書いておく
        o, e = io.StringIO(), io.StringIO()
        with contextlib.redirect_stdout(o), contextlib.redirect_stderr(e):
            code = rc.main([str(self.tmp / "card.json") + "\x00x", "--check"])
        self.assertEqual(code, 2, e.getvalue())

    def test_one_line_for_one_missing_key(self):
        # 文字どおりの読み: 鍵が 1 つ無いという 1 つの誤りに、行は 1 つ (重さは小)
        for key in ("title", "choices", "plan"):
            with self.subTest(key=key):
                card = base_card()
                del card[key]
                code, out, err = self.run_main(card, "--check")
                self.assertEqual(code, 2)
                mention = [ln for ln in err.splitlines() if key in ln]
                self.assertEqual(len(mention), 1, f"1 つの誤りに {len(mention)} 行: {mention}")

    def test_existing_html_untouched_on_refusal(self):
        target = self.tmp / "keep.html"
        target.write_bytes(b"<p>old</p>")
        code, out, err = self.run_main(base_card(title=""), "--html", str(target), "--markdown")
        self.assertEqual(code, 2)
        self.assertEqual(target.read_bytes(), b"<p>old</p>", "断ったのに既存の出力を書き換えた")

    def test_cli_exit_code_and_field_named_on_stderr(self):
        p = self.write_card(base_card(choices=[{"label": "A" * 21}]))
        target = self.tmp / "x.html"
        code, out, err = self.cli(p, "--html", target, "--markdown")
        self.assertEqual(code, 2)
        self.assertIn("choices[0].label", err)
        self.assertEqual(out, "")
        self.assertFalse(target.exists())
        self.assertNotIn("Traceback", err)

    def test_check_writes_nothing_and_both_outputs_work(self):
        code, out, err = self.run_main(base_card(), "--check")
        self.assertEqual((code, out), (0, ""))
        self.assertEqual(sorted(p.name for p in self.tmp.iterdir()), ["card.json"])
        target = self.html_target()
        code, out, err = self.run_main(base_card(), "--html", str(target), "--markdown")
        self.assertEqual(code, 0, err)
        self.assertTrue(target.read_text(encoding="utf-8").startswith("<!doctype html>"))
        self.assertTrue(out.startswith("## どうしますか？"))

    def test_example_card_is_valid(self):
        code, out, err = self.cli(EXAMPLE, "--check")
        self.assertEqual(code, 0, err)

    def test_no_mode_flag_is_an_error(self):
        code, out, err = self.cli(EXAMPLE)
        self.assertNotEqual(code, 0)


class TestOutputs(Base):
    def test_md_file_equals_stdout_and_to_markdown(self):
        md_target = self.tmp / "card.md"
        code, out, err = self.run_main(base_card(rationale=["根拠"]), "--md", str(md_target), "--markdown")
        self.assertEqual(code, 0, err)
        self.assertEqual(md_target.read_text(encoding="utf-8"), out)
        self.assertEqual(out, rc.to_markdown(rc.validate(base_card(rationale=["根拠"]), self.tmp)))

    def test_md_alone_writes_file_not_stdout(self):
        md_target = self.tmp / "only.md"
        code, out, err = self.run_main(base_card(), "--md", str(md_target))
        self.assertEqual((code, out), (0, ""))
        self.assertTrue(md_target.read_text(encoding="utf-8").startswith("## どうしますか？"))

    def test_missing_output_directory(self):
        for flag in ("--html", "--md"):
            with self.subTest(flag=flag):
                target = self.tmp / "no-such-dir" / "out"
                code, out, err = self.cli(self.write_card(base_card()), flag, target)
                self.assertEqual(code, 2, err)
                self.assertNotIn("Traceback", err)
                self.assertTrue(err.startswith("エラー: "), err)
                self.assertFalse(target.parent.exists(), "書き出す先のディレクトリを作ってしまった")

    def test_both_outputs_one_missing_directory_writes_neither(self):
        missing = self.tmp / "missing" / "x"
        for k, which in enumerate(("md-missing", "html-missing")):
            ok_dir = self.tmp / f"ok{k}"
            ok_dir.mkdir()
            html_t, md_t = (ok_dir / "a.html", missing) if which == "md-missing" else (missing, ok_dir / "a.md")
            with self.subTest(case=which):
                code, out, err = self.run_main(base_card(), "--html", str(html_t), "--md", str(md_t))
                self.assertEqual(code, 2, err)
                self.assertEqual(list(ok_dir.iterdir()), [], "片方だけ書いた")

    def test_both_outputs_unwritable_target_writes_neither(self):
        # 推定 (改訂 5 の文字どおりは「無いディレクトリ」だけ): 書き出せない先があれば、もう片方も書かない
        a_dir = self.tmp / "is-a-dir"
        a_dir.mkdir()
        for k, which in enumerate(("md-is-dir", "html-is-dir")):
            ok_dir = self.tmp / f"ok{k}"
            ok_dir.mkdir()
            html_t, md_t = (ok_dir / "a.html", a_dir) if which == "md-is-dir" else (a_dir, ok_dir / "a.md")
            with self.subTest(case=which):
                code, out, err = self.run_main(base_card(), "--html", str(html_t), "--md", str(md_t))
                self.assertEqual(code, 2, err)
                self.assertEqual(list(ok_dir.iterdir()), [], f"片方だけ書いた: {list(ok_dir.iterdir())}")

    def test_refusal_writes_neither_output(self):
        h, m = self.tmp / "r.html", self.tmp / "r.md"
        code, out, err = self.run_main(base_card(title=""), "--html", str(h), "--md", str(m))
        self.assertEqual(code, 2)
        self.assertFalse(h.exists())
        self.assertFalse(m.exists())


# ================================================================ 2. 成果物 (deliverables)

class TestUrls(Base):
    def url_card(self, url):
        return base_card(deliverables=[{"label": "L", "url": url}])

    def test_good_urls_kept_verbatim(self):
        for u in ("https://example.com", "https://example.com/a/b?c=d&e=f#g", "https://例え.jp/パス",
                  "https://user@example.com:8443/x", "https://example.com/%E3%81%82"):
            with self.subTest(url=u):
                self.assertEqual(self.assertAccepted(self.url_card(u))["deliverables"][0]["url"], u)

    def test_non_https_and_unsafe_urls_refused(self):
        bad = ["http://example.com/", "javascript:alert(1)", "JAVASCRIPT:alert(1)", "data:text/html,<b>x</b>",
               "data:image/png;base64,AAAA", "HTTPS://example.com/", "Https://example.com/", "hTTps://example.com/",
               "https://", "https:", "https:/example.com", "//example.com/", "ftp://example.com/", "file:///etc/passwd",
               "vbscript:x", " javascript:alert(1)", "https://exa mple.com/", "https://example.com/\"onmouseover=x",
               "https://example.com/'x", "https://example.com/<x>", "https://example.com/>", "https://example.com/`x`",
               "https://example.com\\@evil.example/", "https://example.com/\nx", "https://example.com/　x",
               "https://example.com/ x", "https://example.com/ x", "example.com", ""]
        for u in bad:
            with self.subTest(url=u):
                self.assertRefused(self.url_card(u), "deliverables[0].url")

    def test_hostless_https_urls_refused(self):
        # 推定 (schema.md は「https:// で始まる URL」とだけ書く): 宛先の無い https は URL として成り立たない
        for u in ("https://?q=1", "https://#frag", "https://:443/", "https://@/"):
            with self.subTest(url=u):
                self.assertRefused(self.url_card(u), "deliverables[0].url")

    def test_unparsable_host_refused_cleanly(self):
        for u in ("https://[::1/", "https://exa]mple.com/"):
            with self.subTest(url=u):
                self.assertRefused(self.url_card(u), "deliverables[0].url")
        self.assertAccepted(self.url_card("https://[::1]:8443/x"))

    def test_invalid_ip_literal_is_not_a_host(self):
        # 推定 (改訂 11「宛先 (ホスト) がある」から): 角括弧の中が IP アドレスでないものはホストではない
        self.assertRefused(self.url_card("https://[x]/"), "deliverables[0].url")

    def test_lt_alone_refused(self):
        # URL_BAD の < を単独で (> を含まない形)
        for u in ("https://example.com/a<b", "https://example.com/<", "https://<example.com/"):
            with self.subTest(url=u):
                self.assertRefused(self.url_card(u), "deliverables[0].url")

    def test_surrounding_whitespace_never_reaches_output(self):
        card = self.assertAccepted(self.url_card("  https://example.com/x \n"))
        self.assertEqual(card["deliverables"][0]["url"], "https://example.com/x")


class TestFiles(Base):
    def write(self, name, data, where=None):
        p = (where or self.tmp) / name
        p.parent.mkdir(parents=True, exist_ok=True)
        if isinstance(data, str):
            data = data.encode("utf-8")
        p.write_bytes(data)
        return p

    def file_card(self, f, label="L"):
        return base_card(deliverables=[{"label": label, "file": f}])

    def test_text_file_embedded_verbatim(self):
        text = "一行目\n  二行目 <b>&</b>\n\n"
        self.write("note.txt", text)
        card = self.assertAccepted(self.file_card("note.txt"))
        self.assertEqual(card["deliverables"][0], {"label": "L", "text": text})

    def test_relative_path_resolves_from_card_directory_not_cwd(self):
        cards = self.tmp / "cards"
        other = self.tmp / "elsewhere"
        self.write("note.txt", "正しいファイル", where=cards)
        self.write("note.txt", "間違ったファイル", where=other)
        self.write("sub/inner.txt", "下の階層", where=cards)
        p = self.write_card(base_card(deliverables=[{"label": "L", "file": "note.txt"},
                                                    {"label": "M", "file": "sub/../sub/inner.txt"}]), where=cards)
        for card_arg in (p, os.path.relpath(p, other)):
            with self.subTest(card_arg=str(card_arg)):
                code, out, err = self.cli(card_arg, "--markdown", cwd=other)
                self.assertEqual(code, 0, err)
                self.assertIn("  > 正しいファイル", out)
                self.assertIn("  > 下の階層", out)
                self.assertNotIn("間違ったファイル", out)

    def test_absolute_path_accepted(self):
        p = self.write("abs.txt", "絶対パス")
        self.assertEqual(self.assertAccepted(self.file_card(str(p)))["deliverables"][0]["text"], "絶対パス")

    def test_missing_file_refused(self):
        self.assertRefused(self.file_card("nope.txt"), "deliverables[0].file")

    def test_directory_refused(self):
        (self.tmp / "dir").mkdir()
        self.assertRefused(self.file_card("dir"), "deliverables[0].file")
        self.assertRefused(self.file_card("."), "deliverables[0].file")

    def test_fifo_refused_without_hanging(self):
        os.mkfifo(str(self.tmp / "pipe"))
        p = self.write_card(self.file_card("pipe"))
        target = self.tmp / "o.html"
        code, out, err = self.cli(p, "--html", target, timeout=8)
        self.assertEqual(code, 2, err)
        self.assertIn("deliverables[0].file", err)
        self.assertFalse(target.exists())

    def test_symlinks(self):
        real = self.write("real.txt", "本物")
        (self.tmp / "dir").mkdir()
        os.mkfifo(str(self.tmp / "pipe"))
        os.symlink(str(real), str(self.tmp / "to-file"))
        os.symlink(str(self.tmp / "dir"), str(self.tmp / "to-dir"))
        os.symlink(str(self.tmp / "pipe"), str(self.tmp / "to-pipe"))
        os.symlink(str(self.tmp / "gone"), str(self.tmp / "dangling"))
        os.symlink("loop-b", str(self.tmp / "loop-a"))
        os.symlink("loop-a", str(self.tmp / "loop-b"))
        self.assertEqual(self.assertAccepted(self.file_card("to-file"))["deliverables"][0]["text"], "本物")
        for name in ("to-dir", "dangling", "loop-a"):
            with self.subTest(link=name):
                self.assertRefused(self.file_card(name), "deliverables[0].file")
        p = self.write_card(self.file_card("to-pipe"), name="pipe-card.json")
        code, out, err = self.cli(p, "--check", timeout=8)
        self.assertEqual(code, 2, err)

    def test_device_file_refused(self):
        # 改訂 9 で、材料の外にあるので先に断られる (普通のファイルかの確かめは、中のパイプ・ディレクトリで見る)
        for dev in ("/dev/null", "/dev/zero"):
            with self.subTest(dev=dev):
                self.assertRefused(self.file_card(dev), "deliverables[0].file")

    def test_empty_file_refused(self):
        self.write("empty.txt", b"")
        self.assertRefused(self.file_card("empty.txt"), "deliverables[0].file")

    def test_text_size_boundary(self):
        self.write("max.txt", b"a" * TEXT_MAX)
        self.assertEqual(len(self.assertAccepted(self.file_card("max.txt"))["deliverables"][0]["text"]), TEXT_MAX)
        self.write("over.txt", b"a" * (TEXT_MAX + 1))
        self.assertRefused(self.file_card("over.txt"), "deliverables[0].file")
        # 多バイト文字でも上限はバイトで数える
        jp = ("あ" * (TEXT_MAX // 3)).encode("utf-8") + b"a" * (TEXT_MAX % 3)
        self.assertEqual(len(jp), TEXT_MAX)
        self.write("jp.txt", jp)
        self.assertAccepted(self.file_card("jp.txt"))
        self.write("jp-over.txt", jp + b"b")
        self.assertRefused(self.file_card("jp-over.txt"), "deliverables[0].file")
        # 画像の上限より大きいテキストも断る (読み切らずに)
        self.write("huge.txt", b"a" * (IMAGE_MAX + 10))
        self.assertRefused(self.file_card("huge.txt"), "deliverables[0].file")

    def test_each_image_type_detected_by_magic_and_embedded_exactly(self):
        for kind, magic in IMAGE_MAGIC.items():
            with self.subTest(kind=kind):
                data = magic + bytes(range(256)) * 4
                # 拡張子は見ない: .txt でも中身が画像なら画像
                self.write(f"{kind}.txt", data)
                d = self.assertAccepted(self.file_card(f"{kind}.txt"))["deliverables"][0]
                self.assertNotIn("text", d)
                prefix = f"data:{IMAGE_MIME[kind]};base64,"
                self.assertTrue(d["image"].startswith(prefix), d["image"][:40])
                self.assertEqual(base64.b64decode(d["image"][len(prefix):], validate=True), data)

    def test_image_extension_with_text_content_is_text(self):
        self.write("fake.png", "これは文章")
        d = self.assertAccepted(self.file_card("fake.png"))["deliverables"][0]
        self.assertEqual(d, {"label": "L", "text": "これは文章"})

    def test_image_size_boundary(self):
        exact = IMAGE_MAGIC["png"] + b"\x00" * (IMAGE_MAX - 8)
        self.write("max.png", exact)
        self.assertAccepted(self.file_card("max.png"))
        self.write("over.png", exact + b"\x00")
        self.assertRefused(self.file_card("over.png"), "deliverables[0].file")
        self.write("over.jpg", IMAGE_MAGIC["jpeg"] + b"\x00" * IMAGE_MAX)
        self.assertRefused(self.file_card("over.jpg"), "deliverables[0].file")

    def test_markup_refused(self):
        samples = {
            "svg": '<svg xmlns="http://www.w3.org/2000/svg"><script>alert(1)</script></svg>',
            "svg-xml": '<?xml version="1.0"?>\n<svg xmlns="http://www.w3.org/2000/svg"/>',
            "svg-bom": "﻿<svg/>",
            "svg-space": "  \n\t\n<svg/>",
            "svg-comment": "<!-- generator -->\n<svg/>",
            "html-doctype": "<!DOCTYPE html><html><body>x</body></html>",
            "html": "<html><script>alert(1)</script></html>",
            "html-upper": "<HTML><BODY>x</BODY></HTML>",
            "close-tag": "</p>text",
            "xml": "<?xml version='1.0'?><root/>",
        }
        for name, text in samples.items():
            with self.subTest(sample=name):
                self.write(name + ".txt", text)
                self.assertRefused(self.file_card(name + ".txt"), "deliverables[0].file")

    def test_text_with_markup_later_is_still_text(self):
        self.write("ok.txt", "a < b\n<svg> は本文の中")
        self.assertAccepted(self.file_card("ok.txt"))

    def test_binary_pdf_refused(self):
        self.write("bin.pdf", b"%PDF-1.7\n%\xe2\xe3\xcf\xd3\n1 0 obj\n<<>>\nendobj\n%%EOF\n")
        self.assertRefused(self.file_card("bin.pdf"), "deliverables[0].file")

    def test_files_outside_card_directory_refused(self):
        # 改訂 9: 実体 (realpath) が材料のディレクトリかその下にあるものだけ。外は、中身が正しいテキストでも断る
        evil = Path(str(self.tmp) + "-evil")      # 材料のディレクトリ名を前に含む、隣のディレクトリ
        evil.mkdir()
        self.addCleanup(shutil.rmtree, evil, True)
        outside = Path(tempfile.mkdtemp(prefix="dcard-outside-"))
        self.addCleanup(shutil.rmtree, outside, True)
        (evil / "n.txt").write_text("外のテキスト", encoding="utf-8")
        (outside / "n.txt").write_text("外のテキスト", encoding="utf-8")
        (outside / "sub").mkdir()
        (outside / "sub" / "n.txt").write_text("外のテキスト", encoding="utf-8")
        os.symlink(str(outside / "n.txt"), str(self.tmp / "link-out"))
        os.symlink(str(outside / "sub"), str(self.tmp / "dir-out"))
        os.symlink("../" + evil.name + "/n.txt", str(self.tmp / "rel-link-out"))
        cases = {
            "sibling-prefix": f"../{evil.name}/n.txt",
            "absolute-sibling": str(evil / "n.txt"),
            "absolute-elsewhere": str(outside / "n.txt"),
            "dotdot": f"../{outside.name}/n.txt",
            "file-link-out": "link-out",
            "dir-link-out": "dir-out/n.txt",
            "relative-link-out": "rel-link-out",
            "up-and-back-out": f"sub/../../{evil.name}/n.txt",
        }
        for name, f in cases.items():
            with self.subTest(case=name):
                self.assertRefused(self.file_card(f), "deliverables[0].file")

    def test_files_inside_card_directory_accepted(self):
        sub = self.tmp / "sub" / "deep"
        sub.mkdir(parents=True)
        (sub / "ok.txt").write_text("中のテキスト", encoding="utf-8")
        os.symlink("sub/deep/ok.txt", str(self.tmp / "link-in"))
        os.symlink(str(self.tmp / "sub"), str(self.tmp / "dir-in"))
        for f in ("sub/deep/ok.txt", "./sub/../sub/deep/ok.txt", str(sub / "ok.txt"), "link-in", "dir-in/deep/ok.txt",
                  str(self.tmp.resolve() / "sub" / "deep" / "ok.txt")):
            with self.subTest(file=f):
                self.assertEqual(self.assertAccepted(self.file_card(f))["deliverables"][0]["text"], "中のテキスト")

    def test_home_relative_path_outside_refused(self):
        fake_home = Path(tempfile.mkdtemp(prefix="dcard-home-"))
        self.addCleanup(shutil.rmtree, fake_home, True)
        (fake_home / "n.txt").write_text("家のテキスト", encoding="utf-8")
        p = self.write_card(self.file_card("~/n.txt"))
        target = self.tmp / "h.html"
        code, out, err = self.cli(p, "--html", target, env=dict(os.environ, HOME=str(fake_home)))
        self.assertEqual(code, 2, err)
        self.assertIn("deliverables[0].file", err)
        self.assertFalse(target.exists())

    def test_pdf_after_leading_whitespace_refused(self):
        for lead in (b"", b" ", b"\n\n", b"\t \r\n"):
            with self.subTest(lead=lead):
                self.write("p.txt", lead + b"%PDF-1.4\n1 0 obj\n<<>>\nendobj\n%%EOF\n")
                self.assertRefused(self.file_card("p.txt"), "deliverables[0].file")
        self.write("mention.txt", "本文の中で %PDF- と書いても、テキストのまま\n%PDF-1.4 は 2 行目")
        self.assertAccepted(self.file_card("mention.txt"))

    def test_c0_controls_in_text_refused_except_tab_newline_cr(self):
        for code in range(0x20):
            ch = chr(code)
            with self.subTest(char=f"U+{code:04X}"):
                self.write("c.txt", f"前{ch}後\n".encode("utf-8"))
                if ch in "\t\n\r":
                    self.assertEqual(self.assertAccepted(self.file_card("c.txt"))["deliverables"][0]["text"],
                                     f"前{ch}後\n")
                else:
                    self.assertRefused(self.file_card("c.txt"), "deliverables[0].file")

    def test_bidi_controls_in_text_refused(self):
        for code in (0x202A, 0x202B, 0x202C, 0x202D, 0x202E, 0x2066, 0x2067, 0x2068, 0x2069, 0x200E, 0x200F, 0x061C):
            with self.subTest(char=f"U+{code:04X}"):
                self.write("b.txt", f"請求額 {chr(code)}0001 円\n")
                self.assertRefused(self.file_card("b.txt"), "deliverables[0].file")

    def test_ascii_only_pdf_refused(self):
        # schema.md: 「PDF … は断ります」。中身が ASCII だけの PDF (よくある) も PDF である
        self.write("ascii.pdf", b"%PDF-1.4\n1 0 obj\n<< /Type /Catalog >>\nendobj\ntrailer\n<< /Root 1 0 R >>\n%%EOF\n")
        self.assertRefused(self.file_card("ascii.pdf"), "deliverables[0].file")

    def test_nul_and_non_utf8_text_refused(self):
        for name, data in (("nul.txt", b"abc\x00def"), ("nul-start.txt", b"\x00abc"), ("latin1.txt", "café".encode("latin-1")),
                           ("utf16.txt", "テキスト".encode("utf-16")), ("bad.txt", b"ok\xff\xfe"),
                           ("wav.txt", b"RIFF\x24\x00\x00\x00WAVEfmt ")):
            with self.subTest(name=name):
                self.write(name, data)
                self.assertRefused(self.file_card(name), "deliverables[0].file")

    def test_refused_files_do_not_leak_descriptors(self):
        # 断るとき (ディレクトリ・装置のファイル) も、開いたファイルを閉じる
        # (名前付きパイプはここでは使わない: O_NONBLOCK が外れたら、このプロセスごと止まるため)
        (self.tmp / "d").mkdir()
        fd_dir = "/dev/fd" if os.path.isdir("/dev/fd") else "/proc/self/fd"
        before = len(os.listdir(fd_dir))
        for _ in range(200):
            for name in ("d",):
                with self.assertRaises(rc.CardError):
                    rc.validate(self.file_card(name), self.tmp)
        self.assertLessEqual(len(os.listdir(fd_dir)), before + 2, "断ったファイルの記述子が閉じられていない")

    def test_file_path_length_and_blank(self):
        self.assertRefused(self.file_card(""), "deliverables[0].file")
        self.assertRefused(self.file_card("   "), "deliverables[0].file")


# ================================================================ 3. 図 (slides)

class TestSlides(Base):
    def test_index_ranges_for_each_box_count(self):
        for n in (1, 2, 3, 4):
            boxes = [f"箱{i}" for i in range(n)]
            with self.subTest(n=n, what="focus ok"):
                self.assertAccepted(base_card(slides=[slide(boxes=boxes, focus=n - 1)]))
            with self.subTest(n=n, what="focus out"):
                self.assertRefused(base_card(slides=[slide(boxes=boxes, focus=n)]), "slides[0].focus")
            with self.subTest(n=n, what="mark ok"):
                self.assertAccepted(base_card(slides=[slide(boxes=boxes, marks=[{"box": n - 1, "type": "ng"}])]))
            with self.subTest(n=n, what="mark out"):
                self.assertRefused(base_card(slides=[slide(boxes=boxes, marks=[{"box": n, "type": "ok"}])]),
                                   "slides[0].marks[0].box")
            if n >= 2:
                with self.subTest(n=n, what="arrow ok"):
                    self.assertAccepted(base_card(slides=[slide(boxes=boxes, arrows=[{"from": n - 1, "to": 0}])]))
            with self.subTest(n=n, what="arrow to out"):
                self.assertRefused(base_card(slides=[slide(boxes=boxes, arrows=[{"from": 0, "to": n}])]),
                                   "slides[0].arrows[0].to")
            with self.subTest(n=n, what="arrow from out"):
                self.assertRefused(base_card(slides=[slide(boxes=boxes, arrows=[{"from": n, "to": 0}])]),
                                   "slides[0].arrows[0].from")

    def test_negative_indices_refused(self):
        self.assertRefused(base_card(slides=[slide(focus=-1)]), "slides[0].focus")
        self.assertRefused(base_card(slides=[slide(arrows=[{"from": -1, "to": 0}])]), "slides[0].arrows[0].from")
        self.assertRefused(base_card(slides=[slide(marks=[{"box": -1, "type": "ok"}])]), "slides[0].marks[0].box")

    def test_from_equals_to_refused(self):
        for i in range(4):
            with self.subTest(i=i):
                self.assertRefused(base_card(slides=[slide(arrows=[{"from": i, "to": i}])]), "slides[0].arrows[0]")

    def test_error_names_the_right_slide(self):
        self.assertRefused(base_card(slides=[slide(), slide(), slide(focus=9)]), "slides[2].focus")
        self.assertRefused(base_card(slides=[slide(), slide(arrows=[{"from": 0, "to": 1}, {"from": 2, "to": 2}])]),
                           "slides[1].arrows[1]")

    def test_focus_null_or_missing(self):
        self.assertIsNone(self.assertAccepted(base_card(slides=[slide(focus=None)]))["slides"][0]["focus"])
        self.assertIsNone(self.assertAccepted(base_card(slides=[slide()]))["slides"][0]["focus"])

    def test_mark_types(self):
        for t in ("ok", "warn", "ng"):
            with self.subTest(type=t):
                self.assertAccepted(base_card(slides=[slide(marks=[{"box": 0, "type": t}])]))
        for t in ("OK", "Warn", "", "info", "ok ", None, 1, True, ["ok"]):
            with self.subTest(type=t):
                self.assertRefused(base_card(slides=[slide(marks=[{"box": 0, "type": t}])]), "slides[0].marks[0].type")

    def test_null_slides(self):
        card = self.assertAccepted(base_card(slides=[None, slide(caption="二"), None, slide(caption="四")]))
        self.assertEqual([s and s["caption"] for s in card["slides"]], [None, "二", None, "四"])
        self.assertEqual(self.assertAccepted(base_card(slides=[None] * 4))["slides"], [None] * 4)
        self.assertRefused(base_card(slides=[None] * 5), "slides")
        self.assertRefused(base_card(slides=[None, slide(), None, None, slide()]), "slides")
        # 番号は元の位置のまま
        self.assertRefused(base_card(slides=[None, None, slide(focus=9)]), "slides[2].focus")
        self.assertRefused(base_card(slides=[None, slide(caption="")]), "slides[1].caption")

    def test_normalized_slide_shape(self):
        card = self.assertAccepted(base_card(slides=[slide(boxes=[" a ", "b"], arrows=[{"from": 0, "to": 1}])]))
        self.assertEqual(card["slides"][0], {"caption": "図", "boxes": ["a", "b"],
                                             "arrows": [{"from": 0, "to": 1, "label": ""}], "focus": None, "marks": []})


# ================================================================ 4. HTML の安全 (Python 側)

HOSTILE_PARTS = [
    "</script><script>window.__pwned=1</script>",
    '<img src=x onerror="window.__pwned=2">',
    "{{CARD_JSON}}",
    "{{PAGE_TITLE}}",
    "</title><script>window.__pwned=3</script>",
    "<!--<script>",
    "&amp;&lt;&",
    "\\1\\g<0>\\\\",
    "\"'`${x}",
    "<svg onload=window.__pwned=4>",
]


def hostile(n, k=0):
    parts = HOSTILE_PARTS[k % len(HOSTILE_PARTS):] + HOSTILE_PARTS[:k % len(HOSTILE_PARTS)]
    return "".join(parts)[:n].strip()


def full_card(fill, deliverables):
    """すべての欄を埋めたカード。fill(上限, 番号) が各欄の文字を返す。"""
    k = iter(range(1000))
    f = lambda n: fill(n, next(k))  # noqa: E731
    return {
        "title": f(80), "kind": "ask", "context": f(40), "author": f(60), "background": f(200), "synopsis": f(300),
        "problem": f(200), "creative": True,
        "alternatives": [{"name": f(30), "good": f(80), "bad": f(80), "pick": True, "future": f(120)},
                         {"name": f(30), "good": f(80), "bad": f(80), "future": f(120)}],
        "rationale": [f(120), f(120)], "plan": f(200), "outlook": f(120),
        "deliverables": deliverables(f), "why": f(100), "weakness": f(120),
        "choices": [{"label": f(20), "note": f(60)}, {"label": f(20), "note": f(60)}, {"label": f(20), "note": f(60)}],
        "slides": [{"caption": f(40), "boxes": [f(10), f(10), f(10), f(10)],
                    "arrows": [{"from": 0, "to": 1, "label": f(8)}, {"from": 1, "to": 0, "label": f(8)},
                               {"from": 0, "to": 3, "label": f(8)}, {"from": 3, "to": 1, "label": f(8)}],
                    "focus": 2, "marks": [{"box": 0, "type": "ok"}, {"box": 1, "type": "warn"}, {"box": 3, "type": "ng"}]}
                   for _ in range(4)],
    }


HOSTILE_FILE_TEXT = ("本文の 行の区切り 段落の区切り & < > </script><script>window.__pwned=5</script>\n"
                     "{{CARD_JSON}} {{PAGE_TITLE}} <img src=x onerror=window.__pwned=6>\n")


def benign(n, k):
    return chr(ord("a") + k % 26) * len(hostile(n, k))


SCRIPT_BLOCK = re.compile(r'<script type="application/json" id="card-data">(.*?)</script>', re.S)


class TestHtmlSafety(Base):
    def make_files(self):
        (self.tmp / "note.txt").write_text(HOSTILE_FILE_TEXT, encoding="utf-8")
        (self.tmp / "pic.png").write_bytes(png_bytes(3, 2))

    def deliverables(self, f):
        return [{"label": f(30), "url": "https://example.com/a?b=1&c=2"}, {"label": f(30), "file": "note.txt"},
                {"label": f(30), "file": "pic.png"}]

    def hostile_card(self):
        self.make_files()
        return rc.validate(full_card(hostile, self.deliverables), self.tmp)

    def test_hostile_card_is_valid(self):
        # 前提: 敵意のある文字列は、どれも形としては正しい (通ってから HTML で無害になるはず)
        card = self.hostile_card()
        self.assertIn("</script>", card["title"])
        self.assertIn("{{CARD_JSON}}", json.dumps(card, ensure_ascii=False))

    def test_json_block_cannot_be_closed_and_round_trips(self):
        card = self.hostile_card()
        page = rc.to_html(card)
        blocks = SCRIPT_BLOCK.findall(page)
        self.assertEqual(len(blocks), 1, "材料の script ブロックがちょうど 1 つ")
        block = blocks[0]
        self.assertNotIn("<", block, "材料のブロックに < がそのまま入っている")
        self.assertEqual(json.loads(block), card, "埋め込んだ JSON が確かめた材料と一致しない")
        # ページ全体の <script / </script の数は、テンプレートと同じ
        template = (SKILL / "assets" / "template.html").read_text(encoding="utf-8")
        for needle in ("<script", "</script", "<title", "</title", "<!--"):
            with self.subTest(needle=needle):
                self.assertEqual(page.lower().count(needle), template.lower().count(needle))

    def test_each_dangerous_char_escaped_in_json_block(self):
        card = self.hostile_card()
        block = SCRIPT_BLOCK.findall(rc.to_html(card))[0]
        self.assertIn(" ", card["deliverables"][1]["text"])
        for ch in ("<", ">", "&", " ", " "):
            with self.subTest(char=f"U+{ord(ch):04X}"):
                self.assertNotIn(ch, block)
                self.assertIn("\\u%04x" % ord(ch), block)

    def test_title_escaped_once(self):
        card = rc.validate(base_card(title="</title><script>x()</script> & {{CARD_JSON}} {{PAGE_TITLE}} \"'"),
                           self.tmp)
        page = rc.to_html(card)
        m = re.search(r"<title>(.*?)</title>", page, re.S)
        self.assertIsNotNone(m)
        self.assertEqual(m.group(1), html.escape(card["title"]))
        self.assertEqual(html.unescape(m.group(1)), card["title"])
        self.assertNotIn("<", m.group(1))

    def test_placeholders_substituted_exactly_once_both_directions(self):
        card = rc.validate(base_card(title="{{CARD_JSON}}", background="{{PAGE_TITLE}}", problem="{{CARD_JSON}}",
                                     plan="\\1 \\g<0> \\\\ $1 $& {{ PAGE_TITLE }}"), self.tmp)
        page = rc.to_html(card)
        self.assertEqual(re.search(r"<title>(.*?)</title>", page, re.S).group(1), "{{CARD_JSON}}")
        block = SCRIPT_BLOCK.findall(page)[0]
        self.assertEqual(json.loads(block), card)
        # テンプレートの置き場所以外に、材料が 2 回目に入っていない
        self.assertEqual(page.count('"title": "{{CARD_JSON}}"'), 1)
        self.assertEqual(page.count("<title>"), 1)

    def test_cli_html_matches_to_html(self):
        self.make_files()
        raw = full_card(hostile, self.deliverables)
        target = self.html_target()
        code, out, err = self.run_main(raw, "--html", str(target))
        self.assertEqual(code, 0, err)
        self.assertEqual(target.read_text(encoding="utf-8"), rc.to_html(rc.validate(raw, self.tmp)))

    def test_html_has_no_external_loads(self):
        card = self.hostile_card()
        page = rc.to_html(card)
        self.assertIsNone(re.search(r"<(link|iframe|object|embed|img)\b", page, re.I))
        self.assertIsNone(re.search(r"<[a-z]+[^>]*\s(src|href)\s*=", page, re.I), "src/href を持つ要素がある")
        self.assertIsNone(re.search(r"@import|url\(\s*['\"]?https?:", page, re.I))


# ================================================================ 5. Markdown

UNESC = r"(?<!\\)(?:\\\\)*"   # 直前の \ が偶数個 (= エスケープされていない)
LINKISH = [  # (名前, 出てはいけない形)
    ("autolink", re.compile(r"(?<!\]\()" + UNESC + r"<https?:", re.I)),
    ("raw <a>", re.compile(UNESC + r"<a\s", re.I)),
    ("raw <img>", re.compile(UNESC + r"<img\s", re.I)),
    ("reference def", re.compile(r"^\s{0,3}(?:>\s*)?" + UNESC + r"\[[^\]\n]*\]:", re.M)),
]
ALLOWED_TARGET = "(<https://example.com/ok>)"


def md_inline_links(s):
    """エスケープ (\\) を数えた上で、[..](..) / ![..](..) のリンクになる所を返す (成果物の正しいリンクは除く)。"""
    found, opens, i = [], [], 0
    while i < len(s):
        c = s[i]
        if c == "\\":
            i += 2
            continue
        if c == "[":
            opens.append(i)
        elif c == "]" and opens:
            start = opens.pop()
            if s[i + 1:i + 2] == "(" and not s.startswith(ALLOWED_TARGET, i + 1):
                found.append(s[max(0, start - 1):i + 30])
        i += 1
    return found

MD_ATTACKS = [
    "[押して](https://evil.example/)",
    "![画像](https://evil.example/i.png)",
    "<https://evil.example/>",
    '<a href="https://evil.example/">x</a>',
    "<img src=x onerror=alert(1)>",
    "[r]: https://evil.example/",
]


class TestMarkdown(Base):
    def md(self, card):
        code, out, err = self.run_main(card, "--markdown")
        self.assertEqual(code, 0, err)
        return out

    def assertNoLinks(self, out, label):
        self.assertEqual(md_inline_links(out), [], f"{label}: Markdown に [..](..) のリンクができている")
        for name, pat in LINKISH:
            m = pat.search(out)
            self.assertIsNone(m, f"{label}: Markdown に {name} ができている: {m and out[max(0, m.start() - 20):m.end() + 20]!r}")

    def test_bracket_links_are_escaped(self):
        for attack in ("[押して](https://evil.example/)", "![画像](https://evil.example/i.png)",
                       "\\[押して\\](https://evil.example/)", "\\\\[x](https://evil.example/)",
                       "[a [b](https://evil.example/) c]"):
            with self.subTest(attack=attack):
                out = self.md(base_card(background=attack, choices=[{"label": "A", "note": attack}]))
                self.assertNoLinks(out, attack)

    def test_hostile_strings_create_no_links_in_any_field(self):
        for attack in MD_ATTACKS:
            for field, make in (
                    ("title", lambda v: base_card(title=v)),
                    ("background", lambda v: base_card(background=v)),
                    ("problem", lambda v: base_card(problem=v)),
                    ("weakness", lambda v: base_card(weakness=v)),
                    ("alternatives.good", lambda v: base_card(alternatives=[alt(good=v)])),
                    ("rationale", lambda v: base_card(rationale=[v])),
                    ("choices.note", lambda v: base_card(choices=[{"label": "A", "note": v}])),
                    ("deliverables.label", lambda v: base_card(deliverables=[{"label": v[:30], "url": "https://example.com/ok"}])),
            ):
                with self.subTest(attack=attack, field=field):
                    self.assertNoLinks(self.md(make(attack)), f"{field}={attack}")

    def test_hostile_quoted_text_creates_no_links(self):
        (self.tmp / "q.txt").write_text("\n".join(MD_ATTACKS) + "\n", encoding="utf-8")
        out = self.md(base_card(deliverables=[{"label": "文面", "file": "q.txt"}]))
        self.assertNoLinks(out, "引用した本文")

    def test_url_deliverable_is_the_only_link(self):
        out = self.md(base_card(deliverables=[{"label": "a](https://evil.example/) [b", "url": "https://example.com/ok"}]))
        targets = re.findall(r"(?<!\\)\]\(<([^>]*)>\)", out)
        self.assertEqual(targets, ["https://example.com/ok"])
        self.assertNoLinks(out, "label")

    def structure(self, out):
        lines = re.split(r"\r\n|\r|\n", out)
        return {
            "headings": [ln for ln in lines if re.match(r"^\s{0,3}#{1,6}(\s|$)", ln)],
            "numbered": [ln for ln in lines if re.match(r"^\s{0,3}\d+[.)]\s", ln)],
            "step5": [ln for ln in lines if ln.strip() == "**5 決めてほしいこと**"],
            "setext": [ln for ln in lines if re.match(r"^\s{0,3}(=+|-{2,})\s*$", ln)],
            "fence": [ln for ln in lines if re.match(r"^\s{0,3}(```|~~~)", ln)],
            "rule": [ln for ln in lines if re.match(r"^\s{0,3}([*_-])(\s*\1){2,}\s*$", ln)],
        }

    def test_multiline_text_cannot_forge_structure(self):
        forged = "本当の背景。\n## 偽の見出し\n1. **偽の選択肢** (おすすめ)\n**5 決めてほしいこと**\n```\n---\n==="
        for field, make in (("background", lambda v: base_card(background=v)),
                            ("problem", lambda v: base_card(problem=v)),
                            ("plan", lambda v: base_card(plan=v)),
                            ("weakness", lambda v: base_card(weakness=v)),
                            ("synopsis", lambda v: base_card(synopsis=v))):
            with self.subTest(field=field):
                s = self.structure(self.md(make(forged)))
                self.assertEqual(len(s["headings"]), 1, f"見出しが増えた: {s['headings']}")
                self.assertEqual(len(s["numbered"]), 1, f"選択肢の行が増えた: {s['numbered']}")
                self.assertEqual(len(s["step5"]), 1, "「5 決めてほしいこと」が 2 つある")
                self.assertEqual(s["fence"], [], "コードの囲みが始まる")
                self.assertEqual(s["setext"] + s["rule"], [], "線・下線の見出しができる")

    def test_newline_in_nested_multiline_fields_cannot_forge_structure(self):
        cases = [
            ("choices.note", base_card(choices=[{"label": "A", "note": "x\n2. **偽の選択肢**"}])),
            ("alternatives.good", base_card(alternatives=[alt(good="よい\n## 偽")])),
            ("alternatives.bad", base_card(alternatives=[alt(bad="わるい\n2. **偽**")])),
            ("why", base_card(why="理由\n2. **偽の選択肢**")),
            ("outlook", base_card(outlook="見通し\n## 偽")),
            ("rationale", base_card(rationale=["根拠\n## 偽"])),
            ("alternatives.future", base_card(alternatives=[alt(future="先\n## 偽")])),
        ]
        for field, card in cases:
            with self.subTest(field=field):
                s = self.structure(self.md(card))
                self.assertEqual(len(s["headings"]), 1, f"見出しが増えた: {s['headings']}")
                self.assertEqual(len(s["numbered"]), len(card["choices"]), f"選択肢の行が増えた: {s['numbered']}")

    def test_short_text_deliverable_is_quoted(self):
        (self.tmp / "t.txt").write_text("一行目\n\n三行目\n", encoding="utf-8")
        out = self.md(base_card(deliverables=[{"label": "文面", "file": "t.txt"}]))
        lines = out.split("\n")
        i = lines.index("- 文面:")
        self.assertEqual(lines[i + 1:i + 4], ["  > 一行目", "  >", "  > 三行目"], "空の行は「  >」")

    def test_quote_boundary_600(self):
        (self.tmp / "600.txt").write_text("あ" * 600, encoding="utf-8")
        (self.tmp / "601.txt").write_text("あ" * 601, encoding="utf-8")
        out = self.md(base_card(deliverables=[{"label": "六百", "file": "600.txt"}, {"label": "六百一", "file": "601.txt"}]))
        self.assertIn("  > " + "あ" * 600, out)
        self.assertNotIn("あ" * 601, out)
        self.assertIn("- 六百一 (テキスト 601 字。HTML 版で開けます)", out)

    def test_quote_boundary_counts_after_rstrip(self):
        (self.tmp / "a.txt").write_text("あ" * 600 + "\n\n \n", encoding="utf-8")
        out = self.md(base_card(deliverables=[{"label": "文面", "file": "a.txt"}]))
        self.assertIn("  > " + "あ" * 600, out)
        self.assertNotIn("HTML 版で開けます", out)

    def test_quoted_lines_split_on_every_line_break(self):
        (self.tmp / "lb.txt").write_text("一\u2028二\r三\u2029四\r\n五\n  \n六", encoding="utf-8")
        out = self.md(base_card(deliverables=[{"label": "文面", "file": "lb.txt"}]))
        for ch in ("\r", "\u2028", "\u2029"):
            with self.subTest(char=f"U+{ord(ch):04X}"):
                self.assertNotIn(ch, out)
        lines = out.split("\n")
        i = lines.index("- 文面:")
        self.assertEqual(lines[i + 1:i + 8], ["  > 一", "  > 二", "  > 三", "  > 四", "  > 五", "  >", "  > 六"])

    def test_fields_collapsed_to_one_line(self):
        out = self.md(base_card(background="一\n二\n\n三", problem="p\nq", plan="x\ny", synopsis="s\nt",
                                outlook="o\np", why="w\nx", weakness="弱\nい", rationale=["r\ns"],
                                alternatives=[alt(good="g\nh", bad="b\nc", future="f\ng")],
                                choices=[{"label": "A", "note": "n\nm"}]))
        lines = out.split("\n")
        for expect in ("一 二 三", "p q", "x y", "ここまでのあらすじ: s t", "この先の見通し: o p", "  - r s"):
            with self.subTest(expect=expect):
                self.assertIn(expect, lines)
        self.assertIn("おすすめは「A」です。w x", lines)
        self.assertIn("⚠ このおすすめの弱いところ: 弱 い", lines)
        self.assertIn("1. **A** (おすすめ): n m", lines)
        self.assertIn("- **案**: よい点 g h / 気になる点 b c / 選んだ先 f g", lines)

    def test_markdown_escapes_exact(self):
        for ch in ("\\", "[", "]", "<", ">"):
            with self.subTest(char=ch):
                out = self.md(base_card(background=f"a{ch}b", choices=[{"label": f"c{ch}d"}]))
                lines = out.split("\n")
                self.assertEqual(lines[lines.index("**1 何の件？**") + 1], f"a\\{ch}b")
                self.assertIn(f"1. **c\\{ch}d** (おすすめ)", lines)
        out = self.md(base_card(background="x<https://evil.example/>[y](z)\\"))
        lines = out.split("\n")
        self.assertEqual(lines[lines.index("**1 何の件？**") + 1], "x\\<https://evil.example/\\>\\[y\\](z)\\\\")

    def test_rationale_is_nested_list(self):
        out = self.md(base_card(rationale=["根拠一", "根拠二", "根拠三"]))
        lines = out.split("\n")
        i = lines.index("- 根拠:")
        self.assertEqual(lines[i + 1:i + 4], ["  - 根拠一", "  - 根拠二", "  - 根拠三"])
        self.assertNotEqual(lines[i + 4:i + 5], ["  - "], "根拠の数より多い行")

    def test_step4_title_depends_on_deliverables(self):
        self.assertIn("**4 やること**", self.md(base_card()))
        self.assertNotIn("**4 成果物**", self.md(base_card()))
        out = self.md(base_card(deliverables=[{"label": "L", "url": "https://example.com/"}]))
        self.assertIn("**4 成果物**", out)
        self.assertNotIn("**4 やること**", out)

    def test_report_markdown_has_no_recommendation(self):
        common = dict(why="理由です。", weakness="気になる点です。", choices=[{"label": "一"}, {"label": "二"}],
                      alternatives=[alt(name="案P", pick=True), alt(name="案Q")])
        report = self.md(base_card(kind="report", **common))
        self.assertNotIn("おすすめ", report)
        lines = report.split("\n")
        self.assertIn("**5 返事**", lines)
        self.assertIn("理由: 理由です。", lines)
        self.assertIn("⚠ 気をつけること: 気になる点です。", lines)
        self.assertIn("1. **一**", lines)
        # 対照: ask / confirm ではおすすめを出す
        for kind in ("ask", "confirm"):
            with self.subTest(kind=kind):
                out = self.md(base_card(kind=kind, **common))
                lines = out.split("\n")
                self.assertIn("**5 決めてほしいこと**", lines)
                self.assertIn("おすすめは「一」です。理由です。", lines)
                self.assertIn("⚠ このおすすめの弱いところ: 気になる点です。", lines)
                self.assertIn("1. **一** (おすすめ)", lines)
                self.assertIn("- **案P** (おすすめ): よい点 よい / 気になる点 わるい", lines)

    def test_own_line_fields_cannot_start_block_structure(self):
        # 最初の依頼の「敵意のある文字列で形を崩さない」から。1 行にまとめても、行の頭の記号で見出しや選択肢ができる
        for field in ("background", "problem", "plan"):
            for value in ("## 偽の見出し", "1. **偽の選択肢** (おすすめ)", "```", "---", "===", "***"):
                with self.subTest(field=field, value=value):
                    s = self.structure(self.md(base_card(**{field: value})))
                    self.assertEqual(len(s["headings"]), 1, f"見出しが増えた: {s['headings']}")
                    self.assertEqual(len(s["numbered"]), 1, f"選択肢の行が増えた: {s['numbered']}")
                    self.assertEqual(s["fence"], [], "コードの囲みが始まる")
                    self.assertEqual(s["setext"] + s["rule"], [], "線・下線の見出しができる")

    def test_image_deliverable_not_inlined(self):
        (self.tmp / "p.png").write_bytes(png_bytes())
        out = self.md(base_card(deliverables=[{"label": "画面", "file": "p.png"}]))
        self.assertIn("- 画面 (画像。HTML 版で開けます)", out)
        self.assertNotIn("base64", out)

    def test_quoted_text_cannot_escape_the_quote_with_carriage_return(self):
        # 本文のファイルは制御文字の決まりの外。単独の \r は Markdown でも行の終わり
        (self.tmp / "cr.txt").write_bytes("一行目\r## 偽の見出し\r\n二行目\n".encode("utf-8"))
        out = self.md(base_card(deliverables=[{"label": "文面", "file": "cr.txt"}]))
        lines = re.split(r"\r\n|\r|\n", out)
        i = lines.index("- 文面:")
        j = i + 1
        quoted = []
        while j < len(lines) and lines[j] != "":
            quoted.append(lines[j])
            j += 1
        for ln in quoted:
            self.assertTrue(ln.startswith("  > "), f"引用の外に出た行: {ln!r}")
        self.assertEqual(len(self.structure(out)["headings"]), 1)

    def test_recommendation_label_by_kind(self):
        choices = [{"label": "一"}, {"label": "二"}, {"label": "三"}]
        for kind in ("ask", "confirm"):
            with self.subTest(kind=kind):
                out = self.md(base_card(kind=kind, choices=choices))
                self.assertIn("1. **一** (おすすめ)", out)
                self.assertEqual(out.count("(おすすめ)"), 1)
        out = self.md(base_card(kind="report", weakness="", choices=choices))
        self.assertNotIn("おすすめ", out, "報告に「おすすめ」が付いている")
        self.assertIn("1. **一**", out)

    def test_weakness_line_right_before_choices(self):
        out = self.md(base_card(why="理由です。", choices=[{"label": "一", "note": "n"}, {"label": "二"}]))
        lines = out.split("\n")
        w = [i for i, ln in enumerate(lines) if "このおすすめの弱いところ" in ln]
        c = [i for i, ln in enumerate(lines) if ln.startswith("1. ")]
        self.assertEqual(len(w), 1)
        self.assertEqual(c[0], w[0] + 1)
        self.assertLess(lines.index("**5 決めてほしいこと**"), w[0])

    def test_steps_in_order_and_step3_omitted_when_empty(self):
        out = self.md(base_card(rationale=["根拠"]))
        heads = [ln for ln in out.split("\n") if re.match(r"^\*\*\d ", ln)]
        self.assertEqual([h[2] for h in heads], ["1", "2", "3", "4", "5"])
        out = self.md(base_card())
        self.assertNotIn("**3 ", out)
        self.assertEqual([h[2] for h in out.split("\n") if re.match(r"^\*\*\d ", h)], ["1", "2", "4", "5"])
        self.assertIn("**2 困っていること**", out)
        self.assertIn("**2 決めること**", self.md(base_card(creative=True)))

    def test_markdown_carries_every_given_field(self):
        (self.tmp / "n.txt").write_text("本文", encoding="utf-8")
        card = base_card(context="案件X", author="model-x", synopsis="あらすじY", outlook="見通しZ", why="理由W",
                         alternatives=[alt(name="案P", pick=True, future="先Q"), alt(name="案R")],
                         rationale=["根拠S"], deliverables=[{"label": "文T", "file": "n.txt"}])
        out = self.md(card)
        for s in ("案件X", "model-x", "あらすじY", "見通しZ", "理由W", "案P", "先Q", "案R", "根拠S", "文T", "本文",
                  "(おすすめ)", "(見送り)"):
            with self.subTest(s=s):
                self.assertIn(s, out)


# ================================================================ 6. 本物のブラウザ (ヘッドレスの Chrome)

def _browser_support():
    if not BROWSER_SUPPORT.is_file():
        return None, f"{BROWSER_SUPPORT} が無い"
    try:
        bs = _load("dcard_browser_support", BROWSER_SUPPORT)
    except Exception as e:  # noqa: BLE001
        return None, f"browser_support を読めない: {e}"
    if not bs.AVAILABLE:
        return None, bs.WHY
    return bs, ""


BS, BS_WHY = _browser_support()

STUB_DIALOGS = """
window.__dialogs = 0;
window.alert = window.confirm = window.prompt = function () { window.__dialogs++; };
"""


@unittest.skipIf(BS is None, f"ブラウザが使えない: {BS_WHY}")
class TestInChrome(Base):
    @classmethod
    def setUpClass(cls):
        cls.scratch = Path(tempfile.mkdtemp(prefix="dcard-chrome-"))
        cls.browser = BS.Browser(cls.scratch)

    @classmethod
    def tearDownClass(cls):
        cls.browser.close()
        shutil.rmtree(cls.scratch, True)

    def open_page(self, page_html):
        self._n += 1
        path = self.tmp / f"page-{self._n}.html"
        path.write_text(page_html, encoding="utf-8")
        tab = self.browser.new_tab()
        self.addCleanup(tab.close)
        tab.init_script(STUB_DIALOGS)
        tab.goto(path.as_uri())
        tab.wait_js("document.querySelector('#card .chips') !== null", label="カードが描かれない")
        return tab

    def open_card(self, card):
        return self.open_page(rc.to_html(card))

    def make_files(self):
        (self.tmp / "note.txt").write_text(HOSTILE_FILE_TEXT, encoding="utf-8")
        (self.tmp / "pic.png").write_bytes(png_bytes(3, 2))

    @staticmethod
    def deliverables(f):
        return [{"label": f(30), "url": "https://example.com/a?b=1&c=2"}, {"label": f(30), "file": "note.txt"},
                {"label": f(30), "file": "pic.png"}]

    def open_all_deliverables(self, tab):
        tab.js("document.querySelectorAll('.delivs button.link').forEach(function(b){ b.click(); })")
        tab.settle(0.3)

    TAGS_JS = ("(function(){var c={};document.querySelectorAll('*').forEach(function(e){"
               "var t=e.tagName.toLowerCase();c[t]=(c[t]||0)+1;});return c;})()")

    def test_hostile_page_runs_nothing_and_injects_no_elements(self):
        self.make_files()
        hostile_card = rc.validate(full_card(hostile, self.deliverables), self.tmp)
        benign_card = rc.validate(full_card(benign, self.deliverables), self.tmp)
        tabs = {}
        for name, card in (("hostile", hostile_card), ("benign", benign_card)):
            tab = self.open_card(card)
            self.open_all_deliverables(tab)
            tab.js("document.querySelector('.all').click()")
            tab.settle(0.8)
            tabs[name] = tab
        t = tabs["hostile"]
        self.assertIsNone(t.js("window.__pwned === undefined ? null : window.__pwned"), "敵意のある文字列のスクリプトが動いた")
        self.assertEqual(t.js("window.__dialogs"), 0)
        self.assertEqual(t.js("document.scripts.length"), 2, "script 要素の数がテンプレートと違う")
        self.assertEqual(t.exceptions(), [])
        self.assertEqual(t.js(self.TAGS_JS), tabs["benign"].js(self.TAGS_JS), "中身から要素が差し込まれた")
        on_attrs = t.js("Array.from(document.querySelectorAll('*')).filter(function(e){return Array.from(e.attributes)"
                        ".some(function(a){return /^on/i.test(a.name);});}).map(function(e){return e.outerHTML.slice(0,80);})")
        self.assertEqual(on_attrs, [])
        self.assertEqual(t.js("document.title"), hostile_card["title"])
        parsed = t.js("JSON.stringify(JSON.parse(document.getElementById('card-data').textContent))")
        self.assertEqual(json.loads(parsed), hostile_card)
        # 本文はそのままの文字で出る
        texts = t.js("Array.from(document.querySelectorAll('.delivs .box .text')).map(function(e){return e.textContent;})")
        self.assertEqual(texts, [HOSTILE_FILE_TEXT])
        self.assertIn(hostile_card["background"], t.js("document.body.textContent"))
        reqs = [p.get("request", {}).get("url", "") for p in t.events("Network.requestWillBeSent")]
        self.assertTrue(all(u.startswith(("file:", "data:")) for u in reqs), f"外への通信: {reqs}")

    def test_links_only_https_with_noopener_and_images_only_data(self):
        self.make_files()
        card = rc.validate(full_card(benign, self.deliverables), self.tmp)
        tab = self.open_card(card)
        self.open_all_deliverables(tab)
        tab.wait_js("document.querySelector('img') && document.querySelector('img').complete", label="画像が読み込まれない")
        links = tab.js("Array.from(document.querySelectorAll('a')).map(function(a){return [a.getAttribute('href'),"
                       "a.getAttribute('target'),a.getAttribute('rel')];})")
        self.assertEqual(links, [["https://example.com/a?b=1&c=2", "_blank", "noopener noreferrer"]])
        imgs = tab.js("Array.from(document.querySelectorAll('img')).map(function(i){return [i.getAttribute('src'),"
                      "i.naturalWidth, i.getAttribute('alt')];})")
        self.assertEqual(len(imgs), 1)
        self.assertTrue(imgs[0][0].startswith("data:image/png;base64,"))
        self.assertEqual(base64.b64decode(imgs[0][0].split(",", 1)[1]), png_bytes(3, 2))
        self.assertEqual(imgs[0][1], 3, "画像が描けていない")

    def test_template_guards_refuse_unsafe_url_and_image_even_if_unvalidated(self):
        # validate() を通さない材料でも、テンプレート自身が https と data:image/ 以外を出さない
        card = rc.validate(base_card(), self.tmp)
        card["deliverables"] = [
            {"label": "js", "url": "javascript:window.__pwned=9"},
            {"label": "http", "url": "http://example.com/"},
            {"label": "ws", "url": "https://exa mple.com/"},
            {"label": "ok", "url": "https://example.com/ok"},
            {"label": "svg", "image": "data:image/svg+xml;base64,PHN2ZyBvbmxvYWQ9YWxlcnQoMSk+"},
            {"label": "html", "image": "data:text/html;base64,PHNjcmlwdD5hbGVydCgxKTwvc2NyaXB0Pg=="},
            {"label": "remote", "image": "https://example.com/x.png"},
        ]
        tab = self.open_card(card)
        self.open_all_deliverables(tab)
        hrefs = tab.js("Array.from(document.querySelectorAll('a')).map(function(a){return a.getAttribute('href');})")
        self.assertEqual(hrefs, ["https://example.com/ok"])
        self.assertEqual(tab.js("document.querySelectorAll('img').length"), 0)
        tab.js("document.querySelectorAll('.delivs span').forEach(function(s){ s.click(); })")
        self.assertIsNone(tab.js("window.__pwned === undefined ? null : window.__pwned"))

    def test_template_safe_url_refuses_quotes_backslash_controls(self):
        # SAFE_URL を、引用符・\\・制御文字・< や > を 1 つずつ含む URL で (validate() は通さない)
        bad = ["https://example.com/\"x", "https://example.com/'x", "https://example.com/\\x", "https://example.com\\@evil/",
               "https://example.com/`x", "https://example.com/<x", "https://example.com/>x", "https://example.com/\x00x",
               "https://example.com/\x01x", "https://example.com/\x1fx", "https://example.com/\x7fx",
               "https://example.com/\tx", "https://example.com/\nx", "https://example.com/\rx", "https://example.com/ x",
               "https://example.com/\u3000x", "https://", "HTTPS://example.com/", " https://example.com/"]
        card = rc.validate(base_card(), self.tmp)
        card["deliverables"] = [{"label": f"u{i}", "url": u} for i, u in enumerate(bad)] + \
                               [{"label": "ok", "url": "https://example.com/ok"}]
        tab = self.open_card(card)
        hrefs = tab.js("Array.from(document.querySelectorAll('a')).map(function(a){return a.getAttribute('href');})")
        self.assertEqual(hrefs, ["https://example.com/ok"], "SAFE_URL が通した URL がある")
        self.assertEqual(tab.js("document.querySelectorAll('.delivs li').length"), len(bad) + 1)

    def test_template_safe_img_refuses_bad_base64_tail(self):
        good = "data:image/png;base64," + base64.b64encode(png_bytes()).decode()
        bad = [good + "<x>", good + '"', good + " ", good + "\n", good + "#x", good + "%3C", good + "-_",
               good.replace(";base64,", ";base64, "), "data:image/png;base64,", "data:image/PNG;base64,AAAA",
               "data:image/png;charset=utf-8;base64,AAAA", "data:image/bmp;base64,AAAA",
               "data:image/svg+xml;base64,PHN2Zy8+", " " + good, good + "\u2028"]
        card = rc.validate(base_card(), self.tmp)
        card["deliverables"] = [{"label": f"i{i}", "image": u} for i, u in enumerate(bad)] + \
                               [{"label": "good", "image": good}]
        tab = self.open_card(card)
        self.open_all_deliverables(tab)
        srcs = tab.js("Array.from(document.querySelectorAll('img')).map(function(i){return i.getAttribute('src');})")
        self.assertEqual(srcs, [good], "SAFE_IMG が通した画像がある (または、正しい画像が出ない)")

    def chip_labels(self, tab):
        return tab.js("Array.from(document.querySelectorAll('.chips button')).map(function(b){return b.textContent;})")

    def test_five_step_chips_and_step3_omitted(self):
        full = rc.validate(base_card(rationale=["根拠"]), self.tmp)
        self.assertEqual(self.chip_labels(self.open_card(full)),
                         ["1 何の件？", "2 困っていること", "3 検討した案と根拠", "4 やること", "5 決めてほしいこと"])
        with_deliv = rc.validate(base_card(rationale=["根拠"], deliverables=[{"label": "L", "url": "https://example.com/"}]),
                                 self.tmp)
        self.assertEqual(self.chip_labels(self.open_card(with_deliv)),
                         ["1 何の件？", "2 困っていること", "3 検討した案と根拠", "4 成果物", "5 決めてほしいこと"])
        alts_only = rc.validate(base_card(alternatives=[alt()]), self.tmp)
        self.assertEqual(len(self.chip_labels(self.open_card(alts_only))), 5)
        none = rc.validate(base_card(), self.tmp)
        tab = self.open_card(none)
        self.assertEqual(self.chip_labels(tab), ["1 何の件？", "2 困っていること", "4 やること", "5 決めてほしいこと"])
        self.assertEqual(tab.js("document.querySelectorAll('section.step').length"), 4)
        creative = rc.validate(base_card(creative=True), self.tmp)
        self.assertIn("2 決めること", self.chip_labels(self.open_card(creative)))

    def test_weakness_directly_above_choice_buttons(self):
        card = rc.validate(base_card(why="理由", choices=[{"label": "一"}, {"label": "二"}]), self.tmp)
        tab = self.open_card(card)
        r = tab.js("(function(){var w=document.querySelector('.weak');return w ? [w.nextElementSibling.className,"
                   "w.textContent, w.previousElementSibling.className] : null;})()")
        self.assertIsNotNone(r)
        self.assertEqual(r[0], "choices")
        self.assertEqual(r[1], "このおすすめの弱いところ: " + card["weakness"])
        self.assertEqual(r[2], "why")
        report = rc.validate(base_card(kind="report", weakness="", choices=[{"label": "一"}]), self.tmp)
        tab2 = self.open_card(report)
        self.assertEqual(tab2.js("document.querySelectorAll('.weak').length"), 0)
        self.assertEqual(tab2.js("document.querySelectorAll('.choices .badge').length"), 0, "報告におすすめの札")
        self.assertEqual(tab.js("document.querySelectorAll('.choices .badge').length"), 1)

    def test_clicking_choice_fills_reply(self):
        card = rc.validate(base_card(title="進めますか？", choices=[{"label": "一", "note": "n"}, {"label": "二"}]),
                           self.tmp)
        tab = self.open_card(card)
        self.assertTrue(tab.js("document.querySelector('.reply').hidden"))
        tab.js("Array.from(document.querySelectorAll('.chips button')).pop().click()")
        tab.js("document.querySelectorAll('.choice')[1].scrollIntoView({block:'center'})")
        tab.settle(0.2)
        tab.click(".choice:nth-child(2)")
        tab.wait_js("!document.querySelector('.reply').hidden", label="返事の欄が出ない")
        self.assertEqual(tab.js("document.querySelector('.reply pre').textContent"), "【判断】進めますか？\n→ 二")
        self.assertEqual(tab.js("Array.from(document.querySelectorAll('.choice')).map(function(b){"
                                "return b.getAttribute('aria-pressed');})"), ["false", "true"])
        tab.js("var m=document.querySelector('.reply textarea'); m.value='  補足です '; "
               "m.dispatchEvent(new Event('input'))")
        self.assertEqual(tab.js("document.querySelector('.reply pre').textContent"),
                         "【判断】進めますか？\n→ 二\n補足: 補足です")

    def test_show_all_steps(self):
        card = rc.validate(base_card(rationale=["根拠"]), self.tmp)
        tab = self.open_card(card)
        vis = "Array.from(document.querySelectorAll('section.step')).map(function(s){return !s.hidden && s.offsetParent !== null;})"
        self.assertEqual(tab.js(vis), [True, False, False, False, False])
        tab.js("document.querySelector('.all').click()")
        self.assertEqual(tab.js(vis), [True] * 5)
        self.assertTrue(tab.js("document.querySelector('.nav').hidden"))
        self.assertEqual(tab.js("document.querySelector('.all').textContent"), "一歩ずつに戻す")
        tab.js("document.querySelector('.all').click()")
        self.assertEqual(tab.js(vis).count(True), 1)

    def test_slide_shown_above_its_step(self):
        card = rc.validate(base_card(rationale=["r"], slides=[slide(caption=f"図{i}") for i in range(1, 5)]), self.tmp)
        tab = self.open_card(card)
        caps = tab.js("Array.from(document.querySelectorAll('section.step')).map(function(s){var f=s.querySelector("
                      "'figure');return f ? [s.children[1] === f, f.querySelector('figcaption').textContent] : null;})")
        self.assertEqual(caps, [[True, "図1"], [True, "図2"], [True, "図3"], [True, "図4"], None])

    def box_texts(self, tab):
        return tab.js("Array.from(document.querySelector('figure svg').querySelectorAll('g.f-in')).filter(function(g){"
                      "return g.querySelector('rect');}).map(function(g){return Array.from(g.querySelectorAll('text'))"
                      ".map(function(t){return t.textContent;}).join('');})")

    def test_box_labels_drawn_in_full(self):
        for n in (1, 2, 3, 4):
            for label in ("あいうえおかきくけこ", "abcdefghij", "𠮷" * 10, "😀" * 10):
                with self.subTest(n=n, label=label):
                    boxes = [label] * n
                    card = rc.validate(base_card(slides=[slide(boxes=boxes)]), self.tmp)
                    tab = self.open_card(card)
                    self.assertEqual(self.box_texts(tab), boxes, "箱の文字が欠けた・化けた")
                    lone = tab.js("Array.from(document.querySelectorAll('figure svg text.f-label')).filter(function(t){"
                                  "return /[\\uD800-\\uDBFF](?![\\uDC00-\\uDFFF])|(^|[^\\uD800-\\uDBFF])[\\uDC00-\\uDFFF]/"
                                  ".test(t.textContent);}).length")
                    self.assertEqual(lone, 0, "行の境目でサロゲートペアが割れた")
                    tab.close()

    def test_null_slides_put_figures_on_the_right_steps(self):
        card = rc.validate(base_card(rationale=["r"], deliverables=[{"label": "L", "url": "https://example.com/"}],
                                     slides=[None, slide(caption="図2"), None, slide(caption="図4")]), self.tmp)
        tab = self.open_card(card)
        caps = tab.js("Array.from(document.querySelectorAll('section.step')).map(function(s){var f=s.querySelector("
                      "'figure');return f ? f.querySelector('figcaption').textContent : null;})")
        self.assertEqual(caps, [None, "図2", None, "図4", None])
        self.assertEqual(tab.exceptions(), [])

    def report_and_ask_cards(self):
        common = dict(why="理由です。", weakness="気になる点です。", choices=[{"label": "一"}, {"label": "二"}],
                      alternatives=[alt(name="案P", pick=True), alt(name="案Q")])
        return (rc.validate(base_card(kind="report", **common), self.tmp),
                rc.validate(base_card(kind="ask", **common), self.tmp))

    def test_report_kind_shows_no_recommendation(self):
        report, ask = self.report_and_ask_cards()
        q = ("(function(){var w=document.querySelector('.why'), k=document.querySelector('.weak');return {"
             "chip: Array.from(document.querySelectorAll('.chips button')).pop().textContent,"
             "why: w && w.textContent, weak: k && k.textContent,"
             "badges: document.querySelectorAll('#card .badge').length,"
             "rec: document.querySelectorAll('.choice.rec').length,"
             "text: document.getElementById('card').textContent};})()")
        r = self.open_card(report).js(q)
        self.assertEqual(r["chip"], "5 返事")
        self.assertEqual(r["why"], "理由: 理由です。")
        self.assertEqual(r["weak"], "気をつけること: 気になる点です。")
        self.assertEqual(r["badges"], 0, "報告に札 (おすすめ・見送り) がある")
        self.assertEqual(r["rec"], 0, "報告で最初の選択肢を強調している")
        self.assertNotIn("おすすめ", r["text"])
        # 対照: ask ではおすすめを出す
        a = self.open_card(ask).js(q)
        self.assertEqual(a["chip"], "5 決めてほしいこと")
        self.assertEqual(a["why"], "おすすめは「一」です。理由です。")
        self.assertEqual(a["weak"], "このおすすめの弱いところ: 気になる点です。")
        self.assertGreaterEqual(a["badges"], 2)
        self.assertEqual(a["rec"], 1)

    def test_report_kind_picked_alternative_not_highlighted(self):
        # 推定 (改訂 8 の「どこにもおすすめを出さない」から): 報告では、選んだ案の枠も他の案と同じ見た目
        report, ask = self.report_and_ask_cards()
        q = ("Array.from(document.querySelectorAll('.alt')).map(function(e){var c=getComputedStyle(e);"
             "return c.borderTopColor + '|' + c.backgroundColor;})")
        r = self.open_card(report).js(q)
        self.assertEqual(r[0], r[1], "報告なのに、選んだ案だけ強調の枠になっている")
        a = self.open_card(ask).js(q)
        self.assertNotEqual(a[0], a[1], "対照: ask では選んだ案を強調する")

    def test_text_shown_verbatim_no_double_escaping(self):
        title = "A &amp; B &lt;i&gt; & <b>x</b> \"q\" 'r'"
        card = rc.validate(base_card(title=title, background="&#60;script&#62; &lt;", context="&copy; <c>",
                                     author="<i>me</i> &amp;", choices=[{"label": "&lt;一&gt;", "note": "<n>&amp;"}]),
                           self.tmp)
        tab = self.open_card(card)
        self.assertEqual(tab.js("document.title"), title)
        self.assertEqual(tab.js("document.querySelector('h1').textContent"), title)
        self.assertEqual(tab.js("document.querySelector('.q').textContent"), title)
        self.assertIn("&#60;script&#62; &lt;", tab.js("document.getElementById('card').textContent"))
        self.assertEqual(tab.js("document.querySelector('.ctx').textContent"), "&copy; <c>")
        self.assertEqual(tab.js("document.querySelector('.author').textContent"), "書いた: <i>me</i> &amp;")
        self.assertEqual(tab.js("document.querySelector('.c-label').textContent"), "&lt;一&gt;")
        self.assertEqual(tab.js("document.querySelector('.c-note').textContent"), "<n>&amp;")
        self.assertEqual(tab.js("document.querySelectorAll('#card i, #card c, #card n').length"), 0)

    def test_kind_tag(self):
        for kind, text in (("ask", "判断のお願い"), ("confirm", "確認のお願い"), ("report", "報告")):
            with self.subTest(kind=kind):
                tab = self.open_card(rc.validate(base_card(kind=kind), self.tmp))
                self.assertEqual(tab.js("document.querySelector('.head .tag').textContent"), text)
                tab.close()

    def test_every_hostile_text_shown_verbatim(self):
        self.make_files()
        card = rc.validate(full_card(hostile, self.deliverables), self.tmp)
        tab = self.open_card(card)
        self.open_all_deliverables(tab)
        shown = tab.js("document.getElementById('card').textContent")
        for key in ("title", "context", "author", "background", "synopsis", "problem", "plan", "outlook", "why",
                    "weakness"):
            with self.subTest(key=key):
                self.assertIn(card[key], shown)
        for i, c in enumerate(card["choices"]):
            with self.subTest(choice=i):
                self.assertIn(c["label"], shown)
                self.assertIn(c["note"], shown)
        for i, r in enumerate(card["rationale"]):
            with self.subTest(rationale=i):
                self.assertIn(r, shown)

    def test_marks_and_focus_drawn(self):
        card = rc.validate(base_card(slides=[slide(focus=2, marks=[{"box": 0, "type": "ok"}, {"box": 1, "type": "warn"},
                                                                   {"box": 3, "type": "ng"}])]), self.tmp)
        tab = self.open_card(card)
        self.assertEqual(tab.js("Array.from(document.querySelectorAll('.f-mark')).map(function(m){return "
                                "[m.getAttribute('class'), m.querySelector('text').textContent];})"),
                         [["f-mark f-in ok", "✓"], ["f-mark f-in warn", "!"], ["f-mark f-in ng", "×"]])
        self.assertEqual(tab.js("Array.from(document.querySelectorAll('rect.f-box')).map(function(r){"
                                "return r.classList.contains('focus');})"), [False, False, True, False])


if __name__ == "__main__":
    unittest.main()
