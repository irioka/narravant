# NARRAVANT

もっと多くの物語を、声でもっと多くの人へ。

[English](README.md)

バージョン: **0.8.0** — 変更内容は[CHANGELOG.md](CHANGELOG.md)を参照してください。

NARRAVANT は、小説や脚本から、AIで**ナレーション・登場人物の台詞・演技指導を含むオーディオブック用スクリプト**を [Fountain](https://fountain.io/) 形式で生成し、Gemini TTSで朗読する、軽量なローカルアプリケーションです。

小説の**出来事・人物状態・伏線**と原文を参照して場面を計画・執筆します。**Gemini 3.8 Flash TTSのスタイルフィールドとインラインタグに対応する演技指示もAIが自動生成**します。既存の脚本は物語と場面順を保持し、地の文・台詞・演出記法を朗読向けに整えます。

**必要な外部サービスの認証情報は、Gemini APIキー1つだけです。** アプリをセットアップした後は、付属の設定にキーを入れて手元のPCで動かせます。保存にはSQLiteを使い、GPU・ローカルAIモデルのダウンロード・別途のDBサーバーは不要です。Gemini APIの利用料金は別途発生します。

あらすじ・5つの転換点・感情アークの分析にも対応します。BGM・効果音には対応していません。

## スクリーンショット

| 分析ワークベンチ | 5 つの転換点 |
| --- | --- |
| ![NARRAVANT 0.3.1の日本語画面：注文の多い料理店の脚本、感情アーク、再生操作、登場人物の分析](docs/images/workbench-ja.png) | ![NARRAVANT 0.3.1の日本語画面：注文の多い料理店の転換点の詳細](docs/images/turning-points-ja.png) |

サンプル作品：宮沢賢治『注文の多い料理店』（[青空文庫の図書カード](https://www.aozora.gr.jp/cards/000081/card43754.html)）。

### デモ

https://github.com/user-attachments/assets/7b5f117f-1a1b-4eb0-84fe-9057de714e9d

> サンプル作品：宮沢賢治『注文の多い料理店』。出典：[青空文庫の図書カード](https://www.aozora.gr.jp/cards/000081/card43754.html)。

## 主な機能

- **オーディオブック用スクリプト** — 小説または脚本（`.txt` / `.pdf` / `.fountain` / `.fdx`）から、ナレーション・台詞・演技指導を含むFountainを生成します。Native JSONでは作品を復元できます。小説適応は、原文の出来事・人物状態・伏線・関連場面を考慮します。
- **文脈を踏まえた演技レビュー** — 取り込み・分析後に完成稿を物語全体の文脈と照らし合わせ、必要な箇所へ短い演技指導とインラインタグを追加します。発話本文・話者・場面順を保持し、持続する演技は `speechMetadata.style` へ反映します。発話途中の読み方の切替と、推奨される全40表記のインラインタグに対応します。
- **ナレーターの語り口** — シーン番号の横で今回の語り口を入力し、再生を開始できます。場面の局所指示を優先し、設定は保存しません。入力欄とクリアボタンは再生中に無効になり、人物の台詞の読み方は変えません。
- **軽量なローカル構成** — Gemini Developer APIキー1つで生成・声のデザイン・朗読を利用できます。ローカルのPythonサービスとブラウザUIで動き、作品はSQLiteへ保存します。
- **物語の分析** — アップロードした作品から、あらすじ・5 つの転換点・感情アークを生成して保持します。
- **声のデザイン** — 原文の小説・脚本に基づき、生成稿から人物紹介が除かれても年齢感・声質・訛りを声の特徴へ反映します。日本語／英語で声質と普段の読み方を分けて編集し、Geminiで作成した声を話者ごとに割り当てます。Geminiに保存したカスタム音声（stateful voice）は最終利用から1年間保持され、TTSで使うたびに保持期間が更新されます（[Google公式ガイド](https://ai.google.dev/gemini-api/docs/generate-content/speech-generation)）。
- **声の再利用** — タイトルバーの「声を管理」からVoice一覧を開けます。Assignでは最新のCheck textで候補を試聴してから割り当てられます。新規Voiceは既存名を考慮して声質から命名し、キャラクター画面にGeminiの割当Voice名を表示します。
- **再生間隔の調整** — 次のPlayに使うシーン間・話者交代・ナレーション文間の間隔を調整できます。設定は同じ文書を開いている間だけ保持します。
- **発音辞書** — 文書ごとに日本語かな・英語の文字読み（`A P I`）・発音の綴り（`NAS-uh`）を登録します。非Native取り込み時に初期候補を作成し、再生成・追加・修正・削除ができます。確定発音は常に参照し、本文の `{{語|読み}}` がその箇所だけ優先します。補正はTTS送信用コピーに限定し、すべての読みや抑揚の改善を保証するものではありません。
- **リアルタイム再生** — 各発話を脚本順に Gemini TTS で音声化し、WebSocket でストリーミング再生します。生成音声は保存せず、再生のたびに生成します。
- **ローカル保存** — スクリプト・声の特徴・声の割り当て・分析・発音辞書をローカルに保存します。Native JSON v2には辞書も含めて書き出し、v1/v2の両方を取り込めます。
- **日英切替 UI** — 画面表示を英語・日本語で切り替えられます。

## 技術スタック

- **バックエンド** — Python 3.12+、FastAPI、SQLite（Valence 類似検索に `sqlite-vec` を使用）、Google Gemini（分析・Voice Design・TTS）。
- **フロントエンド** — React 19、TypeScript、Vite、Tailwind CSS、i18next（英語 / 日本語）。
- **ツール** — バックエンドは `uv`、フロントエンドは `npm`、セットアップ・起動・テスト・lint は `make` を使用。

## 前提条件

- **Python 3.12+** と [`uv`](https://docs.astral.sh/uv/)。
- **Node.js 24**（`.nvmrc` を参照）と `npm`。
- **`make`**（以下のセットアップ・起動コマンドで使用）。
- 課金を有効にした **Google Gemini Developer API キー**。

## セットアップと起動手順

### 1. 環境設定（.env）
`.env.example` をコピーして `.env` を作成し、必須の環境変数を設定します。
```bash
cp .env.example .env
```
- `GEMINI_API_KEY`: **必須**。Gemini Developer API の API キーを指定します。
- `GEMINI_MODEL`: 原稿分析・脚色用モデル。`gemini-3.8-flash`（既定）と `gemini-4-argon` に対応。
- `GEMINI_TTS_MODEL`: 音声合成モデル（既定: `gemini-3.8-flash-tts`）。
- `SQLITE_DB_PATH`: SQLite データベースファイルのパス（既定: `./runtime/narravant.sqlite3`）。相対パスは `.env` があるリポジトリルートから解決されます。
- `LOCAL_STORAGE_PATH`: スクリプト保存ディレクトリ（既定: `./runtime/storage`）。相対パスは `.env` があるリポジトリルートから解決されます。

付属のローカル構成では、他の既定値を保ったまま `GEMINI_API_KEY` のプレースホルダーを自分のキーへ置き換えて起動できます。生成・分析の設定は `backend/config.yaml` にあり、`gemini.thinking_level` で LOW・MEDIUM・HIGH の思考量を選択します。設定変更後はbackendを再起動してください。この値はTTSの再生設定ではありません。

`backend/config.yaml`の`gemini.safety_threshold`で、脚本生成・分析・TTSの調整可能な4カテゴリの安全設定を共通で変更できます。現在値は`BLOCK_NONE`です。変更後はbackendを再起動し、OFFを選ぶ場合は`"OFF"`と引用してください。Voice Designには対応する設定項目がなく、組込みの保護は引き続き適用されます。

Gemini 4 Argon を使う場合は `.env` に `GEMINI_MODEL=gemini-4-argon` を設定します。Flash を使う場合は `gemini-3.8-flash` に戻します。どちらも同じ Gemini Developer API キーを使い、音声合成には引き続き `GEMINI_TTS_MODEL=gemini-3.8-flash-tts` を指定します。

モデル別の設定は [backend/config.yaml](backend/config.yaml) の `gemini.model_overrides` に定義し、`GEMINI_MODEL` に応じて適用します。Flash は共通の工程別出力上限・stream待機設定を使います。付属の Argon 設定は、思考を含む出力予算の最低値を32,768トークン、接続・chunk待機を1,200秒、HTTP timeout を1,200,000ミリ秒としています。共通の `processing_timeout_seconds` による処理全体の期限も適用されます。値を調整するときは YAML を編集し、backendを再起動してください。更新後の SDK は `cd backend && uv sync --locked` で導入できます。

> [!WARNING]
> **API 利用料金について**
> Gemini API（原稿分析、Voice Design による声の作成、TTS 音声合成）の呼び出しでは、Google Cloud / Gemini Developer API の料金が発生します。アプリ内に費用の見積もりや残高表示 UI はありませんので、利用状況は Google AI Studio のダッシュボード等でご確認ください。

### 2. 起動手順（2プロセス）
バックエンド（FastAPI: 8000）とフロントエンド（Vite: 5173）をまとめて起動します。

```bash
# 依存関係のセットアップ
make init

# 2 プロセスを起動
make run
```
起動後、ブラウザで `http://localhost:5173` にアクセスします。

各プロセスを個別に起動する場合は `make dev-backend`（FastAPI: 8000）と `make dev-frontend`（Vite: 5173）を使います。

### 3. 基本的な使い方

1. 小説または脚本（`.txt` / `.pdf` / `.fountain` / `.fdx` / Native JSON）を取り込みます。進捗を閉じて別の作品で作業を続けられます。取り込みアイコンから戻り、準備ができたら **結果を開く** を選びます。未保存の編集や再生がある場合は、切り替え前に確認します。
2. **分析結果を確認** します（あらすじ・5 つの転換点・感情アーク）。必要に応じて編集・保存します。
3. **声をデザイン・再利用** します。ナレーターと各登場人物の声の特徴からGeminiで声を生成するか、既存の声を試聴して割り当てます。タイトルバーの「声を管理」から一覧を確認できます。
4. **再生** します。声が揃えば Save 前でも、画面上の本文と最新の声の割り当てで現在の段落からリアルタイム再生できます。エディタは朗読中のテキストをハイライトし、自動スクロールします。
5. Native JSON で **書き出し / 取り込み** し、作品をローカルデータベース間で移動できます。

**en / ja** でUIの言語を変更することができます。

## 開発

- `make test` — バックエンド（`pytest`）とフロントエンド（`vitest`）のテストを実行します。
- `make lint` — `ruff`（バックエンド）とフロントエンドの lint を実行します。
- `make clean` — ローカルの仮想環境・`node_modules`・ビルド出力・ローカル DB を削除します。

## プロジェクト構成

```
backend/    FastAPI サービス：API、分析・脚色、Voice Design、TTS、ローカル保存
frontend/   React + Vite の Web クライアント（分析ワークベンチ、再生、日英 UI）
VERSION     リリース番号の正本
```

## バージョニング

本プロジェクトは [セマンティックバージョニング](https://semver.org/lang/ja/) に従います。リリース番号は [`VERSION`](VERSION) に定義し、リリース内容は [`CHANGELOG.md`](CHANGELOG.md) を参照してください。

## 参考文献

NARRAVANT が参照する研究・技術仕様と、その利用箇所・適用の限界は [REFERENCES.md](REFERENCES.md) を参照してください。

## 参加・報告

不具合や改善案は[参加方法](CONTRIBUTING.ja.md)を参照してください。[セキュリティ方針](SECURITY.ja.md)、[アクセシビリティ](ACCESSIBILITY.ja.md)も参照できます。

## ライセンス

ソフトウェアには [MIT License](LICENSE)（Copyright (c) 2026 Masayuki Irioka）を採用しています。入力した本、第三者の素材、生成音声の利用権はこのライセンスでは付与されません。翻案・配布する作品の権利確認は利用者が行ってください。
