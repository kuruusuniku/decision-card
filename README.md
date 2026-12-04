# decision-card (判断カード)

AI エージェントが人に判断・承認・選択を頼むときの「型」です。エージェントがカードの材料 (JSON) を書き、このスキルの道具が、図つきの 1 枚の HTML か、チャットに貼る Markdown にします。

[English summary below](#english)

## どんなカードか

判断に要る情報を、5 つのステップで 1 つずつ見せます。

1. **何の件？**: 前提を知らない人にも分かる背景
2. **困っていること**: 何が問題か (創作なら、何を決めるか)
3. **検討した案と根拠**: おすすめの案と、見送った案。数と出どころ
4. **成果物**: 作ったものを、その場で開ける (文面・画像・リンク)
5. **決めてほしいこと**: 問い、おすすめの理由、**このおすすめの弱いところ**、各ボタンを押したあとに誰が何をするか

ステップ 1〜4 には、箱と矢印の図が付きます。図は、エージェントが書いた材料からページが描きます (エージェントは SVG を書きません)。

<p>
<img src="docs/step3.png" alt="ステップ 3: 検討した案と根拠。比べた案の図と、おすすめ・見送りの案" width="360">
<img src="docs/step5.png" alt="ステップ 5: 決めてほしいこと。おすすめの理由、このおすすめの弱いところ、選択肢、返事" width="360">
</p>

## なぜこの形か

- 判断を頼む文は、背景が遠かったり、押したあとの動きが書かれていなかったりして、判断しにくくなりがちです。
- 利用者に架空の問題で 8 つの形を試してもらい、いちばん楽に判断できたのがこの「図つきの一歩ずつ」でした。
- ただし楽に読めるほど、おすすめをそのまま押しやすくなります。そのため「このおすすめの弱いところ」を、ボタンのすぐ上に必ず出します。

## 使い方

### スキルとして入れる (Claude Code など)

```bash
git clone https://github.com/kuruusuniku/decision-card ~/.claude/skills/decision-card
```

エージェントは、人に判断を頼む場面で [SKILL.md](SKILL.md) を読み、カードを作ります。

### 道具だけを使う

Python 3.9 以上の標準ライブラリだけで動きます。

```bash
python3 scripts/render_card.py assets/example.card.json --check                  # 形を確かめる
python3 scripts/render_card.py assets/example.card.json --html example.html      # 図つきの 1 枚の HTML
python3 scripts/render_card.py assets/example.card.json --md example.md          # Markdown
```

- 形が違うと、違う項目をまとめて出し、終了コード 2 で終わります。
- HTML は外部を読み込まない 1 枚のページです。成果物のテキストと画像は、ページの中に埋め込みます。
- ページで選択肢を押すと、「返事をコピー」で依頼した相手に返す文ができます。

材料の形は [references/schema.md](references/schema.md)、書き方の決まりは [SKILL.md](SKILL.md) と [references/writing.md](references/writing.md) にあります。

## テスト

```bash
python3 -m unittest discover -s tests
```

ブラウザのテストは、Google Chrome と node があるときだけ動きます。無ければ飛ばします。

## ライセンス

MIT

---

## English

**decision-card** is an agent skill for asking a human to make a decision. The agent writes a small JSON "card", and `scripts/render_card.py` turns it into a self-contained HTML page (with simple box-and-arrow figures) or Markdown.

The card walks the reader through five steps: background → the problem → options considered and evidence → the deliverable (openable in place) → the decision. Each choice says who does what after it is pressed, and the card always shows **the weakness of the recommendation** right above the buttons. In a user test with fictional problems, an easier-to-read card made people more likely to accept the recommendation without question.

The skill text and the card labels are written in Japanese. Python 3.9+ standard library only. MIT license.
