#!/usr/bin/env python3
"""
FPのひとりごと - トレンド記事生成スクリプト
以下の3ソースから話題を収集し、FP関連記事を自動生成します。
  1. Google Trends デイリーRSS（日本の急上昇ワード）
  2. NHKニュース 経済カテゴリRSS
  3. 日経電子版 RSS（無料部分）
"""

import os
import json
import re
import hashlib
import time
import urllib.request
from datetime import datetime, timezone, timedelta
from pathlib import Path

import feedparser
import anthropic

# ============================================================
# 設定
# ============================================================
SCRIPT_DIR = Path(__file__).parent
PROJECT_ROOT = SCRIPT_DIR.parent
ARTICLES_DIR = PROJECT_ROOT / "src" / "content" / "articles"
REVIEW_HOLD_DIR = PROJECT_ROOT / "docs" / "review_hold"
DRAFTS_DIR = PROJECT_ROOT / "docs" / "drafts_blog"  # 自動生成した記事の置き場（サイトには出ない。確認後に ARTICLES_DIR へ移す）


def _article_files() -> list:
    """公開済みの記事と、確認待ちの下書きの両方を返す（重複チェック用）"""
    return list(ARTICLES_DIR.glob("*.md")) + list(DRAFTS_DIR.glob("*.md"))

MAX_ARTICLES_PER_RUN = 1  # 1日1本に制限

# 公開前レビュー（事実・重複・編集方針の3段階チェック）のオン／オフ
# 2026-11-05：オフ（既定）。生成した記事はそのまま公開し、しゅうぞうさんの声がけで
# Claudeが内容を確認・修正する運用に戻した。レビュー機能は残してあり、
# 環境変数 REVIEW_ENABLED=1 を付けて実行すればいつでも再開できる。
REVIEW_ENABLED = os.environ.get("REVIEW_ENABLED", "0") == "1"

# 使用モデル
MODEL_TRIAGE = "claude-haiku-5-5"      # 記事化するかの判定（呼び出し回数が多いので軽量モデル）
MODEL_WRITER = "claude-sonnet-5-5"     # 記事本文の執筆
MODEL_REVIEWER = "claude-opus-5-5"     # 事実チェック（web検索あり）
MODEL_CHECKER = "claude-sonnet-5-5"    # 重複チェック・編集方針チェック

# web検索ツール（Opus 5.5 / Sonnet 5.5 等で利用可）
# 検索結果は入力トークンの大半を占めるため、回数を絞ってコストを抑える
WEB_SEARCH_TOOL = {"type": "web_search_20260209", "name": "web_search", "max_uses": 3}

# ソース一覧
TREND_SOURCES = [
    {
        "name": "Google Trends（日本）",
        "url": "https://trends.google.co.jp/trending/rss?geo=JP",
        "type": "trends",  # タイトル＝キーワード
    },
    {
        "name": "NHKニュース 経済",
        "url": "https://www.nhk.or.jp/rss/news/cat4.xml",
        "type": "news",  # タイトル＝ニュース見出し
    },
    {
        "name": "Yahoo!ニュース 経済",
        "url": "https://news.yahoo.co.jp/rss/categories/business.xml",
        "type": "news",
    },
    # 暮らし・家計に近い話題（2026-11-21お試し追加）。FPキーワードで絞り込む
    {
        "name": "NHKニュース 社会",
        "url": "https://www.nhk.or.jp/rss/news/cat1.xml",
        "type": "news",
    },
    {
        "name": "Yahoo!ニュース ライフ",
        "url": "https://news.yahoo.co.jp/rss/categories/life.xml",
        "type": "news",
    },
]

# FP関連キーワード（ニュース記事をフィルタリングするため）
FP_KEYWORDS = [
    "NISA", "iDeCo", "年金", "相続", "保険", "住宅ローン", "金利", "確定申告",
    "税", "投資", "資産", "老後", "社会保険", "雇用", "給付", "介護", "医療",
    "株", "債券", "為替", "日銀", "金融", "不動産", "贈与", "節税", "ふるさと納税",
    "インフレ", "物価", "賃金", "退職", "年収", "所得", "控除", "積立",
    "教育費", "子育て", "児童手当", "保育", "奨学金", "授業料", "無償化", "育休", "家計", "補助金", "給食",
]

# カテゴリ推定キーワード
CATEGORY_KEYWORDS = {
    "NISA・iDeCo": ["NISA", "iDeCo", "投資信託", "積立", "資産運用", "株", "ETF", "インデックス"],
    "社会保険・年金": ["年金", "社会保険", "雇用保険", "健康保険", "介護保険", "給付", "育休", "医療", "高額療養費", "傷病手当", "生活保護", "扶養照会", "セーフティネット", "失業", "賃金", "給料", "給与", "労働基準法", "労働法"],
    "税務・税制改正": ["税", "確定申告", "控除", "節税", "ふるさと納税", "インボイス", "相続税", "贈与税"],
    "不動産・住宅": ["住宅ローン", "不動産", "マンション", "金利", "住宅", "賃貸"],
    "リスク管理・保険": ["保険", "生命保険", "医療保険", "がん保険", "火災保険"],
    "相続・事業承継": ["相続", "遺言", "贈与", "事業承継", "後見"],
    "家計・ライフプラン": ["家計", "ライフプラン", "教育費", "給食", "児童手当", "子育て", "介護費用", "老後", "貯蓄", "生活費", "自動車", "EV", "補助金", "ベビーシッター", "家事支援", "固定費"],
    "金融機関の動向": ["日銀", "銀行", "金融", "為替", "株価", "利上げ", "政策金利"],
}


def guess_category(text: str) -> str:
    """テキストからカテゴリを推定する"""
    scores = {cat: 0 for cat in CATEGORY_KEYWORDS}
    for cat, keywords in CATEGORY_KEYWORDS.items():
        for kw in keywords:
            if kw in text:
                scores[cat] += 1
    best = max(scores, key=scores.get)
    return best if scores[best] > 0 else "家計・ライフプラン"


def get_recent_titles(days: int = 14) -> list:
    """直近days日以内に公開された記事タイトルを返す（同一ニュース重複判定用）"""
    cutoff = datetime.now(timezone.utc).date() - timedelta(days=days)
    recent = []
    for md_file in _article_files():
        try:
            content = md_file.read_text(encoding="utf-8")
            title_match = re.search(r'^title:\s*"?(.+?)"?\s*$', content, re.MULTILINE)
            date_match = re.search(r'^pubDate:\s*"?(\d{4}-\d{2}-\d{2})', content, re.MULTILINE)
            if not title_match or not date_match:
                continue
            pub_date = datetime.strptime(date_match.group(1), "%Y-%m-%d").date()
            if pub_date >= cutoff:
                recent.append(title_match.group(1).strip())
        except Exception:
            continue
    return recent


def fetch_all_topics() -> list:
    """全ソースからトピックを収集する"""
    topics = []

    for source in TREND_SOURCES:
        print(f"  📡 {source['name']} を取得中...")
        try:
            req = urllib.request.Request(
                source["url"],
                headers={"User-Agent": "Mozilla/5.0 (compatible; FPHitorigoto/1.0)"},
            )
            with urllib.request.urlopen(req, timeout=20) as resp:
                raw = resp.read()

            feed = feedparser.parse(raw)
            if not feed.entries:
                print(f"    ⚠️ エントリなし")
                continue

            for entry in feed.entries[:15]:
                title = entry.get("title", "").strip()
                description = re.sub(r"<[^>]+>", "", entry.get("summary", "")).strip()
                text = title + " " + description

                # Google Trendsは全トピック対象、ニュースはFPキーワードでフィルタ
                if source["type"] == "news":
                    if not any(kw in text for kw in FP_KEYWORDS):
                        continue

                topics.append({
                    "title": title,
                    "description": description[:300],
                    "source_name": source["name"],
                    "source_type": source["type"],
                    "link": entry.get("link", "").strip(),
                    "category": guess_category(text),
                })

            print(f"    ✅ {len([t for t in topics if t['source_name'] == source['name']])}件取得")
            time.sleep(1)

        except Exception as e:
            print(f"    ❌ 取得失敗: {e}")
            continue

    return topics


def should_generate_article(topic: dict, recent_titles: list, client: anthropic.Anthropic) -> tuple[bool, str]:
    """記事化する価値があるかをHaikuに判断させる"""

    keyword = topic["title"]
    category = topic["category"]
    source_name = topic["source_name"]
    description = topic["description"]

    recent_titles_text = "\n".join(f"- {t}" for t in recent_titles) if recent_titles else "（なし）"

    prompt = f"""あなたは「FPのひとりごと」というFP受験者・金融機関の若手向けブログの編集者です。
以下のトピックをブログ記事にする価値があるか判断してください。

【情報源】{source_name}
【トピック】{keyword}
【概要】{description}
【推定カテゴリ】{category}

【直近2週間に公開した既存記事の一覧】
{recent_titles_text}

以下の基準で総合的に判断してください：

①FP・お金に関係があるか
- FPの試験範囲または実生活のお金に関連しているか
- 芸能・スポーツ・政治など、FP・お金と無関係ではないか
- 人名や特定商品名のみで、一般的な記事にしにくくないか

②既存記事と「同一のニュースイベント」ではないか（最重要）
- 上の既存記事一覧の中に、このトピックと同じニュース・同じ統計・同じ発表・同じ出来事を扱った記事があれば、切り口や表現が違っても必ず「スキップ」とする
- 例：同じ「税収が過去最高」「日銀短観の発表」「同じ制度改正」などを別の角度で書くのは重複とみなす
- タイトルの文言が違っても、扱っている事実・数字・出来事が同じならスキップする
- 同一ニュースでスキップする場合、理由に「既存記事『（該当タイトル）』と同一ニュースのため重複」と明記する

③既存記事と異なる角度があるか
- 上記②に該当しない場合、制度改正・新しい動向・別の活用法など新しい角度があれば記事化する
- 関連する既存記事が全くない場合は記事化してよい

「記事化する」か「スキップ」のどちらかを最初に書き、次の行に記事タイトル案（記事化する場合のみ）を書いてください。
形式：
記事化する
タイトル案：〇〇〇〇

または：
スキップ
理由：〇〇〇〇"""

    try:
        message = client.messages.create(
            model=MODEL_TRIAGE,
            max_tokens=2000,  # Claude 5は思考トークンもこの枠を使うため余裕を持たせる
            messages=[{"role": "user", "content": prompt}],
        )
        answer = _extract_text(message)
        print(f"    🤖 判断: {answer[:120]}")

        if not answer.startswith("記事化する"):
            return False, ""

        title_match = re.search(r"タイトル案：(.+)", answer)
        title = title_match.group(1).strip() if title_match else f"{keyword}について知っておきたいこと"
        return True, title

    except Exception as e:
        print(f"    ❌ 判断エラー: {e}")
        return False, ""


def generate_article(topic: dict, title: str, client: anthropic.Anthropic) -> "str | None":
    """Sonnetでブログ記事を生成する"""

    system_prompt = """あなたは「FPのひとりごと」というブログの筆者です。
FP1級資格を持ち、金融機関でマネジメント職をしているベテランのファイナンシャルプランナーです。

【ターゲット読者】FP受験者・金融機関の若手。制度・試験との関連を重視。

【文体の特徴】
- 「ですね」「ですよね」「〜してみましょう」など、適度にくだけた口調
- 語りかけの「ですね」「ですよね」「〜ですよね」は、記事全体で2〜3回は入れる（導入・途中・まとめの自然な場所に。多用はしない）
- 読者の気持ちに寄り添う一言（「気になりますよね」「不安になりますよね」など）を、導入かまとめに1か所入れる
- 読者に語りかけるような親しみやすいトーン
- でも内容はしっかり専門的で正確

【記事構成の原則】
- 最初に結論・要点を述べる（冒頭の一文で「何の話か」を明確に）
- 見出し（##、###）で構造を整理する
- 具体的な数字・金額・事例を必ず含める
- 1000〜1500字程度

【必須セクション構成】
1. 導入段落（なぜ今このトピックが注目されているか）
2. 内容の解説（2〜3のセクション）
3. 「FP試験のポイント」セクション（試験との関連がある場合）または「実生活への影響・活用法」
4. まとめ段落

【禁止事項】
- 抽象的だけで終わる言い回し
- 曖昧な結論
- **書き直しの跡・作業メモ・英単語を本文に残さないこと。** 書いている途中で数値や表現の誤りに気づいたら、本文で「→正しくは」「（修正）」のように訂正せず、**最初から正しい内容だけを書く**。本文はすべて日本語で書き、「generally」のような英語を混ぜないこと。「TODO」「要修正」などの作業用の言葉も書かない
- **確かめられる事実を「要確認」でぼかさないこと。** 法人名・制度名・数値・日付など、一般に知られていて確実な事実は断定して書く。「要確認」を使ってよいのは、本当に情報源に書かれておらず自分で確かめようがない点だけ。確かでない数値や日付を書くくらいなら、その数値や日付に触れない
- マークダウンのfrontmatterブロック（---）は含めない。本文だけを出力する
- 文章の途中や段落の先頭に唐突に「ですね。」を挿入しないこと
- 記事本文にURLやリンクを含めないこと
- 所属組織や勤務先が特定できる表現は使わないこと。「金融機関の現場では」のように一般的な表現にすること
- 不確かな情報は断定せず「〜とされています」「要確認です」と明記すること（ただし上の「確かめられる事実をぼかさない」が優先する。一般に確立している制度・名称・数値は断定し、元の情報に書かれていない最新の動向や、情報源ごとに数値が割れている点だけを「要確認」とする）
- 元の情報に登場する第三者の事例（特定の人物の体験談など）を、筆者自身が相談を受けた事例であるかのように書かないこと。また、元の情報にない人物の発言・感情・背景を創作して付け加えないこと
- 事実に基づかない記述は絶対に書かないこと。特に以下は自分の推測で断定しないこと：
  - 「FP試験に出題される」「FP◯級で頻出」など、具体的な試験出題実績・出題範囲の断定（実際に出題されるかどうかは検証できないため、断定的な表現は使わず、一般知識としての解説に留めること）
  - 統計・調査結果の数値（正確な出典を把握していない場合は「〜という調査もあります」など、伝聞・推定であることを明記すること）
  - 法令・制度の施行日や適用条件（不確かな場合は「要確認」と明記すること）
- 制度の「仕組み」そのものを自分の推測で説明しないこと（数値だけでなく、因果の説明も事実確認の対象）：
  - 「AだからBになる」という制度上の因果関係は、元の情報に書かれていない場合、推測で組み立ててはいけない。元の情報にある事実だけを述べ、理由が書かれていないなら「理由は報じられていません」と書くか、その説明自体を省くこと
  - 税・社会保険の制度は、立場や区分によって結論が逆になることが多い。消費税なら課税事業者（一般課税）／簡易課税／免税事業者、所得税なら給与所得者／事業所得者、社会保険なら被用者／第1号被保険者など。区分を特定せずに「〜の人は損をする」「〜は負担が増える」と一括りに断定してはいけない。区分によって異なる場合は「立場によって影響の方向が異なります」と明記すること
  - 特に「減税なのに負担が増える」「給付があるのに手取りが減る」のような直感に反する内容を説明する場合は、その仕組みを推測で補わないこと。元の情報に説明がなければ、断定を避けて事実の提示に留めること
- 同じ事柄について報道機関ごとに数値が異なる場合は、片方だけを採用して断定しないこと。「A社は〜、B社は〜と報じています」のように出典を添えて併記すること
- 記事中に「◯◯年時点」「現在」などの時点を書く場合は、必ず記事の公開日と整合させること。元の情報の報道日が分かる場合はそれに合わせ、分からない場合は時点の表現自体を書かないこと
- 「FP試験のポイント」セクションについて（厳格な基準で判断すること）：
  - 「不動産に関する話題だから不動産分野」のような大分類レベルの連想だけで書いてはいけない。実際にFP技能検定（日本FP協会・きんざい）の教科書・出題範囲表に載っている具体的な項目と一致する場合にのみ書くこと
  - 書いてよい具体例：公的年金（老齢・障害・遺族年金の仕組み）、健康保険・介護保険・雇用保険の基本、高額療養費制度、NISA・iDeCoの制度概要、所得税・相続税・贈与税の基本的な仕組みと控除、借地借家法・区分所有法・建築基準法、不動産の取得・保有・譲渡に関する税金、生命保険・損害保険の基本、相続の基本（法定相続分・遺言・遺留分等）
  - 書いてはいけない例：公営住宅法のような個別の行政法・地方自治体の制度、労働基準法の細かい実務（賃金控除の手続きなど）、生活保護の実務手続き、行動経済学などの学術理論、その他FPの一般的な教科書に載っていないニッチな法律・制度。これらは「不動産」「社会保険」等の大分類に属していても、FP試験の標準的な出題範囲には含まれないことが多いため、確信が持てない限り書かない
  - 少しでも「本当にFP試験の教科書に載っているか自信がない」と感じたら、このセクションは書かず「実生活への影響・活用法」のみにすること。書かないことによる減点はない
  - このセクションを書く場合でも、「FP試験に出題される」「頻出テーマ」のように出題実績を断定してはいけない（制度の解説に留め、出題の有無には触れない）"""

    user_prompt = f"""以下のトピックに関心を持つ読者に向けて、ブログ記事を書いてください。

【情報源】{topic['source_name']}
【トピック】{topic['title']}
【概要】{topic['description']}
【タイトル】{title}
【カテゴリ】{topic['category']}

記事の本文のみを出力してください（frontmatterは不要です）。"""

    try:
        message = client.messages.create(
            model=MODEL_WRITER,
            max_tokens=16000,  # 同上
            messages=[{"role": "user", "content": user_prompt}],
            system=system_prompt,
        )
        return _extract_text(message)
    except Exception as e:
        print(f"    ❌ 記事生成エラー: {e}")
        return None


def generate_note_article(topic: dict, title: str, blog_body: str, client: anthropic.Anthropic) -> "str | None":
    """Sonnetでnote向け記事を生成する"""

    system_prompt = """あなたはnote「FPのひとりごと」の筆者です。
FP1級資格を持ち、金融機関でマネジメント職をしているベテランのファイナンシャルプランナーです。

【ターゲット読者】一般の方・お金に関心がある人。実生活への応用・具体的なエピソードを重視。FP受験者にも参考になる内容。

【ブログとの違い】
- FP試験のポイントセクションは不要
- 制度の説明より「自分ごとに引き寄せた話」を中心に
- 「もしあなたが〜だったら」「実際に〜という相談を受けることがあります」のような一般的な語りかけ（特定の個人を指す具体的な相談エピソードは書かない。下記の禁止事項を参照）
- 1200〜1800字程度（ブログより少し長め・読み物として）

【文体の特徴】
- 親しみやすく、読んでいて温かみがある
- 専門用語は使うが、必ず平易な言葉で補足する
- 「ですね」「ですよね」を自然に使う
- 語りかけの「ですね」「ですよね」を、記事全体で2〜3回は入れる（多用はしない）。冒頭かまとめに、読者の気持ちに寄り添う一言を1か所入れる

【禁止事項】
- FP試験のポイントセクションを入れない
- 書き直しの跡・作業メモ・英単語を本文に残さない。途中で誤りに気づいても「→正しくは」のような訂正は書かず、最初から正しい内容だけを書く。本文はすべて日本語で書く
- マークダウンのfrontmatterブロック（---）は含めない
- 記事本文にURLやリンクを含めない
- 所属組織や勤務先が特定できる表現は使わない
- 不確かな情報は断定せず「〜とされています」と明記する
- 事実に基づかない記述は絶対に書かないこと。統計・調査結果の数値や制度の詳細は、出典を把握していない場合「〜という調査もあります」など伝聞であることを明記すること
- 制度の「仕組み」そのものを推測で説明しないこと。「AだからBになる」という因果関係が元の情報に書かれていない場合、自分で理由を組み立ててはいけない
- 税・社会保険は立場や区分（消費税なら課税事業者・簡易課税・免税事業者、社会保険なら被用者・第1号被保険者など）によって結論が逆になることが多い。区分を特定せずに「〜の人は損をする」と一括りに断定せず、異なる場合は「立場によって影響の方向が変わります」と書くこと
- 同じ事柄で報道機関ごとに数値が違う場合は、片方だけ採用せず「A社は〜、B社は〜と報じています」と併記すること
- 「◯◯年時点」「現在」などの時点表現は、記事の公開日と必ず整合させること。分からない場合は時点の表現自体を書かないこと
- 筆者（あなた）自身が直接体験・相談対応したかのような、具体的な人物・会話・場面の創作は絶対にしないこと。特に以下は禁止：
  - ブログ記事や元の報道で紹介されている第三者の事例（「42歳の長女」「Aさん」など）を、「相談に来られた」「私のところに来た」「話してくれました」のように筆者が実際に対応した相談者として書くこと
  - 事例の人物に実際には言っていない発言（「〜と絶句していました」「笑顔で話してくれました」など）や、元の情報にない具体的な背景・感情・反応を付け加えること
  - 事例を紹介する場合は、必ず「ある報道で紹介されていた事例では」「〜と紹介されています」のように第三者の事例であることを明示し、元の情報に書かれている範囲の事実だけを使うこと
  - 一般的な語りかけ（「こういうご相談を受けることがあります」「実際にそうおっしゃる方もいます」程度の、特定の個人を指さない表現）は許容する"""

    user_prompt = f"""以下のトピックについて、note向けの記事を書いてください。
同じトピックのブログ記事も参考に渡しますが、note記事は一般の方向けに書き直してください。

【トピック】{topic['title']}
【概要】{topic['description']}
【タイトル（note用に適宜調整してOK）】{title}

【参考：ブログ記事の内容】
{blog_body[:800]}

note記事の本文のみを出力してください（frontmatterは不要です）。"""

    note_footer = """

---
📘 FP目線での詳しい解説は、ブログ「FPのひとりごと」でも公開しています。
https://fp-hitorigoto.github.io/fp-hitorigoto/

🎵 FP試験対策は「音楽で覚える」という選択肢も。
歌で覚えるFP3級、YouTube「HINOMARU Study Music」で無料公開中です。
https://www.youtube.com/@hinomaru_study"""

    try:
        message = client.messages.create(
            model=MODEL_WRITER,
            max_tokens=16000,  # 同上
            messages=[{"role": "user", "content": user_prompt}],
            system=system_prompt,
        )
        return _extract_text(message) + note_footer
    except Exception as e:
        print(f"    ❌ note記事生成エラー: {e}")
        return None


def save_note_draft(title: str, body: str, topic_title: str) -> bool:
    """note下書きをdocs/に保存する"""
    note_dir = PROJECT_ROOT / "docs"
    date_str = datetime.now(timezone.utc).strftime("%Y-%m-%d")
    slug = re.sub(r"[^\w]", "-", topic_title, flags=re.UNICODE)
    slug = re.sub(r"-+", "-", slug).strip("-")
    if re.search(r"[^\x00-\x7F]", slug):
        slug = hashlib.md5(topic_title.encode()).hexdigest()[:8]
    filename = f"note_{date_str}_{slug[:30]}.md"
    filepath = note_dir / filename

    note_dir.mkdir(parents=True, exist_ok=True)

    content = f"""# {title}

{body}
"""
    with open(filepath, "w", encoding="utf-8") as f:
        f.write(content)

    print(f"    ✅ note下書き保存: docs/{filename}")
    return True


def extract_excerpt(body: str) -> str:
    lines = body.split("\n")
    for line in lines:
        line = line.strip()
        if line and not line.startswith("#") and not line.startswith("|") and len(line) > 30:
            return line[:100] + ("…" if len(line) > 100 else "")
    return "記事の詳細はこちらをご覧ください。"


def slugify(text: str) -> str:
    text = re.sub(r"[^\w\s-]", "", text, flags=re.UNICODE)
    text = re.sub(r"[\s_]+", "-", text)
    text = text.strip("-")
    if re.search(r"[^\x00-\x7F]", text):
        return "trends-" + hashlib.md5(text.encode()).hexdigest()[:10]
    return "trends-" + text[:40].lower()



# ============================================================
# 公開前レビュー（事実・重複・編集方針）
# ============================================================

def _extract_text(message) -> str:
    """レスポンスからテキストブロックだけを連結して返す"""
    parts = []
    for block in message.content:
        if getattr(block, "type", None) == "text":
            parts.append(block.text)
    return "\n".join(parts).strip()


def _call_review(client, model, prompt, use_search=False, max_tokens=16000, effort="high"):
    """レビュー用の呼び出し。web検索ツール利用時は pause_turn を継いで最後まで回す。"""
    kwargs = {
        "model": model,
        "max_tokens": max_tokens,
        "output_config": {"effort": effort},
    }
    if use_search:
        kwargs["tools"] = [WEB_SEARCH_TOOL]

    messages = [{"role": "user", "content": prompt}]
    collected = []
    for _ in range(3):  # pause_turn の継続は最大3回まで（再送のたび履歴全体が入力に積まれる）
        message = client.messages.create(messages=messages, **kwargs)
        collected.append(_extract_text(message))
        if message.stop_reason != "pause_turn":
            break
        messages.append({"role": "assistant", "content": message.content})
    return "\n".join(t for t in collected if t).strip()


def _parse_verdict(text: str) -> dict:
    """レビュー結果のJSONを取り出す。失敗したら保留扱いにする（安全側に倒す）。"""
    if not text:
        return {"verdict": "hold", "issues": ["レビュー結果が空でした"]}
    m = re.search(r"\{.*\}", text, re.DOTALL)
    if not m:
        return {"verdict": "hold", "issues": ["レビュー結果をJSONとして解釈できませんでした"]}
    try:
        data = json.loads(m.group(0))
    except Exception:
        return {"verdict": "hold", "issues": ["レビュー結果のJSONが壊れていました"]}
    verdict = str(data.get("verdict", "hold")).lower()
    if verdict not in ("ok", "minor", "hold"):
        verdict = "hold"
    issues = data.get("issues") or []
    if isinstance(issues, str):
        issues = [issues]
    return {"verdict": verdict, "issues": [str(i) for i in issues]}


def review_facts(title: str, body: str, pubdate_str: str, client) -> dict:
    """web検索で事実関係を照合する。疑義があれば hold を返す。"""
    prompt = f"""あなたは金融ブログの校閲者です。今日は{pubdate_str}です。
以下の記事を、**web検索を使って実際に裏取りしながら**検証してください。推測で判断せず、必ず検索して確かめること。

**検索は最大3回までしか使えません。** 記事の結論を左右する重要な点から順に、検索の回数を配分してください。
1回の検索でなるべく多くの論点を確かめられるよう、検索語を工夫すること。
検索しきれなかった点は、無理に断定せず「未確認」として指摘に含めてください。

特に次の点を重点的に確認します。
1. 統計・制度の数値（金額、率、枠、指数など）が一次情報と一致しているか
2. 日付・年号・時制が実際の出来事と合っているか。記事中の「◯◯年時点」が公開日と整合しているか
3. **金利・物価などの時点で変わる水準**。「低金利」「ほぼゼロ金利」のような前提が現在も正しいか必ず検索で確認する
4. 制度の仕組みの説明（「AだからBになる」という因果）が正しいか。税・社会保険は立場や区分（課税事業者／免税事業者、被用者／第1号被保険者など）で結論が逆になることがあるため、区分を無視した断定になっていないか
5. 複数条件の判定基準で「かつ／または」を取り違えていないか。記事中の計算例の算数が合っているか
6. 報道ごとに数値が割れている事柄を、片方だけ採用して断定していないか

判定基準：
- "ok"    : 事実関係に問題なし
- "minor" : 表現をやわらげれば足りる程度（断定しすぎ等）で、事実そのものは誤っていない
- "hold"  : 数値・日付・仕組み・計算のいずれかに誤りまたは強い疑いがある（公開を止める）

次のJSONだけを出力してください。説明文は不要です。
{{"verdict": "ok|minor|hold", "issues": ["指摘を1件ずつ。誤りは正しい内容と出典も書く"]}}

記事タイトル: {title}

記事本文:
---
{body}
---"""
    try:
        text = _call_review(client, MODEL_REVIEWER, prompt, use_search=True, effort="medium")
        return _parse_verdict(text)
    except Exception as e:
        print(f"    ⚠️ 事実チェックエラー: {e}")
        return {"verdict": "hold", "issues": [f"事実チェックが実行できませんでした: {e}"]}


def get_recent_articles_meta(days: int = 90) -> list:
    """直近days日の記事のタイトルと要約を返す（重複チェック用）"""
    cutoff = datetime.now(timezone.utc).date() - timedelta(days=days)
    metas = []
    for md_file in _article_files():
        try:
            content = md_file.read_text(encoding="utf-8")
            title_match = re.search(r'^title:\s*"?(.+?)"?\s*$', content, re.MULTILINE)
            date_match = re.search(r'^pubDate:\s*"?(\d{4}-\d{2}-\d{2})', content, re.MULTILINE)
            exc_match = re.search(r'^excerpt:\s*"?(.+?)"?\s*$', content, re.MULTILINE)
            if not title_match or not date_match:
                continue
            if datetime.strptime(date_match.group(1), "%Y-%m-%d").date() >= cutoff:
                metas.append({
                    "title": title_match.group(1).strip(),
                    "excerpt": (exc_match.group(1).strip() if exc_match else ""),
                })
        except Exception:
            continue
    return metas


def review_duplicates(title: str, body: str, client) -> dict:
    """既存記事と内容が重複・酷似していないかを判定する"""
    metas = get_recent_articles_meta(90)
    if not metas:
        return {"verdict": "ok", "issues": []}
    listing = "\n".join(f"- {m['title']}\n  要約: {m['excerpt']}" for m in metas)
    prompt = f"""あなたは金融ブログの編集者です。新しい記事が、既存記事と内容的に重複していないか判定してください。

タイトルの言い回しが違っても、**読者にとって同じ内容になっていれば重複**と判断します。
同じニュースを別角度から扱っているだけ、既存記事の焼き直し、要点がほぼ同じ、といったものが該当します。
一方、同じ制度を扱っていても、新しい事実（新たな発表・新しい数値・続報）が中心なら重複ではありません。

判定基準：
- "ok"    : 既存記事と十分に差別化されている
- "minor" : 一部重なるが、新しい情報が主で公開してよい
- "hold"  : 既存記事と実質的に同じ内容（公開を止める）

次のJSONだけを出力してください。
{{"verdict": "ok|minor|hold", "issues": ["重複する既存記事のタイトルと、どこが重なるか"]}}

新しい記事のタイトル: {title}

新しい記事の本文:
---
{body[:6000]}
---

既存記事の一覧（直近90日）:
{listing}"""
    try:
        text = _call_review(client, MODEL_CHECKER, prompt, max_tokens=8000, effort="medium")
        return _parse_verdict(text)
    except Exception as e:
        print(f"    ⚠️ 重複チェックエラー: {e}")
        return {"verdict": "hold", "issues": [f"重複チェックが実行できませんでした: {e}"]}


def review_editorial(title: str, body: str, category: str, client) -> dict:
    """カテゴリの妥当性・NG表現・試験ポイントの適否を見る"""
    prompt = f"""あなたは金融ブログ「FPのひとりごと」の編集者です。編集方針に沿っているか確認してください。

確認項目：
1. カテゴリが内容と合っているか。選べるのは次の9つだけです。
   税務・税制改正 / 社会保険・年金 / NISA・iDeCo / 不動産・住宅 / 金融機関の動向 / FP試験情報 / リスク管理・保険 / 相続・事業承継 / 家計・ライフプラン
2. 筆者の所属や勤務先が推測できる表現がないか（「金融機関の現場では」「お客さま」「当社」など）
3. 「FP試験のポイント」セクションの扱い。FP技能検定の標準的な出題範囲に含まれる制度を解説しているか。
   範囲外のニッチな制度・学術理論なのに試験ポイントを書いていないか。逆に、範囲内なのに書かれていないか
4. 「FP試験に出題される」「頻出」など、出題実績の断定がないか
5. 第三者の事例を、筆者自身が相談を受けたかのように書いていないか
6. 記事本文にURLやリンクが書かれていないか

判定基準：
- "ok"    : 問題なし
- "minor" : 表現やカテゴリの軽微な調整で足りる
- "hold"  : 方針に反する記述があり、公開前に人の判断が必要

次のJSONだけを出力してください。
{{"verdict": "ok|minor|hold", "issues": ["指摘を1件ずつ"], "suggested_category": "より適切なカテゴリ名（変更不要ならnull）"}}

記事タイトル: {title}
設定されているカテゴリ: {category}

記事本文:
---
{body}
---"""
    try:
        text = _call_review(client, MODEL_CHECKER, prompt, max_tokens=8000, effort="medium")
        result = _parse_verdict(text)
        m = re.search(r'"suggested_category"\s*:\s*"([^"]+)"', text)
        if m and m.group(1) in CATEGORY_KEYWORDS:
            result["suggested_category"] = m.group(1)
        return result
    except Exception as e:
        print(f"    ⚠️ 編集方針チェックエラー: {e}")
        return {"verdict": "hold", "issues": [f"編集方針チェックが実行できませんでした: {e}"]}


def run_reviews(title: str, body: str, category: str, pubdate_str: str, client) -> dict:
    """3段階のレビューをまとめて実行し、公開可否を返す。REVIEW_ENABLED が無効なら何もせず公開扱い"""
    if not REVIEW_ENABLED:
        return {"overall": "ok", "report": [], "suggested_category": None}
    print("    🔎 事実チェック中（web検索）...")
    facts = review_facts(title, body, pubdate_str, client)
    print(f"       → {facts['verdict']}")

    print("    🔎 重複チェック中...")
    dup = review_duplicates(title, body, client)
    print(f"       → {dup['verdict']}")

    print("    🔎 編集方針チェック中...")
    edit = review_editorial(title, body, category, client)
    print(f"       → {edit['verdict']}")

    verdicts = [facts["verdict"], dup["verdict"], edit["verdict"]]
    overall = "hold" if "hold" in verdicts else ("minor" if "minor" in verdicts else "ok")

    lines = []
    for label, res in (("事実", facts), ("重複", dup), ("編集方針", edit)):
        for issue in res["issues"]:
            lines.append(f"[{label}/{res['verdict']}] {issue}")

    return {
        "overall": overall,
        "report": lines,
        "suggested_category": edit.get("suggested_category"),
    }


def save_hold(title: str, body: str, category: str, keyword: str, report: list, note_body: str = "") -> None:
    """公開を保留した記事を docs/review_hold/ に置く（サイトには出ない）"""
    REVIEW_HOLD_DIR.mkdir(parents=True, exist_ok=True)
    date_str = datetime.now(timezone.utc).strftime("%Y-%m-%d")
    slug = slugify(title) or hashlib.md5(keyword.encode()).hexdigest()[:8]
    filepath = REVIEW_HOLD_DIR / f"{date_str}-{slug}.md"

    report_text = "\n".join(f"- {line}" for line in report) or "- （指摘なし。レビューの実行に失敗した可能性があります）"
    content = f"""# 【公開保留】{title}

生成日: {date_str}
カテゴリ案: {category}
元トピック: {keyword}

## レビューでの指摘

{report_text}

---

## ブログ記事（案）

{body}
"""
    if note_body:
        content += f"\n---\n\n## note記事（案）\n\n{note_body}\n"

    filepath.write_text(content, encoding="utf-8")
    print(f"    ⛔ 公開保留: docs/review_hold/{filepath.name}")
    for line in report:
        print(f"       {line}")


def save_article(title: str, body: str, category: str, keyword: str, date_warning: str = "",
                 news_source: str = "", news_link: str = "") -> bool:
    slug = slugify(title)
    date_str = datetime.now(timezone.utc).strftime("%Y-%m-%d")
    filename = f"{date_str}-{slug}.md"
    DRAFTS_DIR.mkdir(parents=True, exist_ok=True)
    filepath = DRAFTS_DIR / filename

    if filepath.exists() or (ARTICLES_DIR / filename).exists():
        slug = slug + "-" + hashlib.md5(keyword.encode()).hexdigest()[:6]
        filename = f"{date_str}-{slug}.md"
        filepath = DRAFTS_DIR / filename

    excerpt = extract_excerpt(body)

    tag_map = {
        "税務・税制改正": ["税金", "税制改正"],
        "社会保険・年金": ["社会保険", "年金"],
        "NISA・iDeCo": ["NISA", "iDeCo", "資産運用"],
        "不動産・住宅": ["不動産", "住宅"],
        "金融機関の動向": ["金融", "銀行"],
        "FP試験情報": ["FP試験", "資格"],
        "相続・事業承継": ["相続", "事業承継"],
        "リスク管理・保険": ["保険", "リスク管理"],
        "家計・ライフプラン": ["家計", "ライフプラン"],
    }
    tags = tag_map.get(category, [])

    title_escaped = title.replace('"', '\\"')
    excerpt_escaped = excerpt.replace('"', '\\"')

    # ニュース由来の記事のみ、取得元のニュース名とURLを情報源欄に入れる
    # （URLはRSSから取得したものだけ。AIが生成した文字列は使わない）
    source_label = "FPひとりごと編集部"
    source_url_line = ""
    if news_source and news_link.startswith(("http://", "https://")):
        source_label += f"（参考：{news_source}）"
        source_url_line = f'sourceUrl: "{news_link}"\n'

    frontmatter = f"""---
title: "{title_escaped}"
pubDate: {date_str}
category: "{category}"
source: "{source_label}"
{source_url_line}tags: {json.dumps(tags, ensure_ascii=False)}
excerpt: "{excerpt_escaped}"
---

"""

    if date_warning:
        warning_comment = f"<!-- ⚠️ 公開前レビューの指摘（軽微）: {date_warning} -->\n\n"
        body = warning_comment + body

    with open(filepath, "w", encoding="utf-8") as f:
        f.write(frontmatter + body)

    print(f"    ✅ 下書き保存: docs/drafts_blog/{filename}")
    if date_warning:
        print(f"    ⚠️ 軽微な指摘あり: {date_warning}")
    return True


def main():
    api_key = os.environ.get("ANTHROPIC_API_KEY")
    if not api_key:
        print("❌ ANTHROPIC_API_KEY が設定されていません")
        return

    client = anthropic.Anthropic(api_key=api_key)
    # 直近2週間の記事タイトルを同一ニュース重複判定に使う
    recent_titles = get_recent_titles(14)

    print("📡 トピックを収集中...\n")
    topics = fetch_all_topics()

    if not topics:
        print("✅ 新着トピックは見つかりませんでした")
        return

    print(f"\n🔍 {len(topics)}件のトピックを確認します\n")

    seen_titles = set()
    generated_keywords = []  # 生成済み記事のキーワード（重複テーマ検出用）
    generated = 0
    held = 0  # レビューで公開保留になった件数

    for topic in topics:
        # 保留になった記事も1回分として数える。数えないとトピックが尽きるまで
        # 生成を繰り返し、レビュー費用が何倍にも膨らむため
        if generated + held >= MAX_ARTICLES_PER_RUN:
            break

        # 同一実行内での重複スキップ
        if topic["title"] in seen_titles:
            continue
        seen_titles.add(topic["title"])

        # 生成済み記事と同じキーワードを含むトピックはスキップ
        topic_lower = topic["title"].lower()
        duplicate_theme = False
        for kw in generated_keywords:
            if kw in topic_lower or topic_lower in kw:
                print(f"    ⏭️ スキップ（同テーマ既出: {kw}）")
                duplicate_theme = True
                break
        if duplicate_theme:
            continue

        print(f"[{topic['source_name']}] {topic['title'][:50]}")

        should_write, title = should_generate_article(topic, recent_titles, client)
        if not should_write:
            print(f"    ⏭️ スキップ")
            continue

        print(f"    📝 記事生成中: {title}")
        body = generate_article(topic, title, client)
        if body:
            date_str = datetime.now(timezone.utc).strftime("%Y-%m-%d")
            category = topic["category"]

            review = run_reviews(title, body, category, date_str, client)

            time.sleep(2)
            print(f"    📝 note下書き生成中...")
            note_body = generate_note_article(topic, title, body, client) or ""

            if review["overall"] == "hold":
                # 事実・重複・方針のいずれかに疑義あり。公開せず保留にする
                save_hold(title, body, category, topic["title"], review["report"], note_body)
                held += 1
            else:
                if review.get("suggested_category"):
                    print(f"    🏷️ カテゴリを修正: {category} → {review['suggested_category']}")
                    category = review["suggested_category"]

                save_note = ""
                if review["overall"] == "minor":
                    save_note = " / ".join(review["report"])

                if save_article(title, body, category, topic["title"], save_note,
                                 topic["source_name"] if topic.get("source_type") == "news" else "",
                                 topic.get("link", "")):
                    recent_titles.append(title)
                    generated_keywords.append(topic["title"].lower())
                    generated += 1
                    if note_body:
                        save_note_draft(title, note_body, topic["title"])

        time.sleep(3)

    print(f"\n🎉 完了: {generated}件のトレンド記事を生成しました")
    if held:
        print(f"⛔ {held}件を公開保留にしました（docs/review_hold/ を確認してください）")


if __name__ == "__main__":
    main()
