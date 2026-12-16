# mika

**会議で話したことも、AI と決めたことも。Mac の中で録音・文字起こしして、会話ログと一緒に検索できます。**

![macOS 14.2+](https://img.shields.io/badge/macOS-14.2%2B-334155) ![Apple Silicon](https://img.shields.io/badge/Apple_Silicon-334155) ![Local-only](https://img.shields.io/badge/Local--only-087F72) ![No PyTorch](https://img.shields.io/badge/No_PyTorch-087F72) [![MIT](https://img.shields.io/badge/license-MIT-5253AA)](LICENSE)

[English](README.md) · [クイックスタート](#クイックスタート) · [詳細ガイド](docs/details.ja.md)

![マイク・システム音声・AI ログ → Mac 内で文字起こしと検索 → SQLite・mmap・stdio MCP](docs/assets/architecture.png)

## Why Mika?

- **専用レコーダー不要。** PLAUD などの機器を持ち歩かず、Mac だけで録音できます。Core Audio Tap で取り込んだ相手の音声と、自分のマイク音声を別々に保存します。
- **オフラインで文字起こし。** 初期設定後は API キーもクラウドへの音声送信も不要です。MLX 版 Qwen3-ASR のモデル読み込み時はオフラインモードを強制します。
- **最大 3 段階の検索。** SQLite の全文検索に、ONNX による意味検索と再ランクを追加できます。PyTorch も Transformers も使いません。
- **Claude Code や Codex から検索。** stdio MCP で発言の録音 ID と時刻を調べたり、自分で指定して取り込んだ AI との会話ログを検索したりできます。

> 録音前に参加者の同意を得てください。クラウド型の MCP クライアントに渡した検索結果は外部に送信されることがあります。[プライバシーについて](docs/details.ja.md#プライバシーについて)

## クイックスタート

**`pip install mika` は別プロジェクトです。** この CLI の配布名は `mika-voice-memory`、実行名と import 名は `mika` です。wheel には録音ヘルパーが含まれないため、録音には下の手順を使ってください。

[動作環境](docs/details.ja.md#動作環境)が整った Mac で、最初の文字起こしまで **5 分が目標**です。初回のビルド、約 2.47 GB の転送、権限の確認にはさらに時間がかかることがあります。

```sh
git clone https://github.com/taito-hozumi/mika.git
cd mika
uv sync --locked --extra asr --extra mcp --extra setup
.venv/bin/mika init
.venv/bin/mika record --source mic --rotate-seconds 10
# マイクを許可して「青いノート」と話し、Ctrl+C を一度押して完了を待つ
.venv/bin/mika tail
```

`mika init` では `speech` を選び、必要なら録音ヘルパーのビルドを許可します。ASR と VAD は手元の絶対パスか `fetch` を選び、検索モデルは Enter で見送れます。取得元・ライセンス・容量を確認して個別に同意したモデルだけを取得します。配布先には IP アドレスと要求ファイルが伝わります。通常の録音・認識・検索では通信しません。

- 文字が出なければ `.venv/bin/mika status` で待機・失敗件数を確認し、必要なら `.venv/bin/mika worker --once` を実行します。[録音の権限](docs/details.ja.md#権限)も確認してください。
- 録音だけなら `init --profile record` と `record --no-transcribe`、保存先だけなら `init --profile storage --offline`。検索モデルを使う場合は同期時に `--extra search` を追加し、既存データには `mika index` を実行します。再同期時も必要な extra をすべて指定してください。
- [手動配置](docs/details.ja.md#音声認識のモデルを配置する)と `mika setup` も使えます。既存設定の編集には `setup` extra が必要です。
- AI クライアントが検索結果を外部送信する可能性があります。`.venv/bin/mika init --print-mcp codex` は登録コマンドを表示します。`claude-code` と `claude-desktop` にも対応し、クライアントの設定は変更しません。[接続ガイド](docs/details.ja.md#mcp-で-aiclaude-などから検索する)

<a name="現在のステータスv010開発者プレビュー"></a>

## 現在のステータス（v0.3.0・開発者プレビュー）

[ロードマップ](docs/roadmap.md)

| 機能 | 現在の状態 |
| --- | --- |
| ローカル保存先・CLI（`init` / `setup` / `doctor` / `status` / `tail` / `list` / `show`） | 動作します |
| `mika record` と Swift 製の録音ヘルパーによる、マイクとシステム音声の録音 | 動作します |
| ローカルの音声認識（MLX 版 Qwen3-ASR）と発話検出（Silero VAD） | 動作します（個別同意で取得、または手動配置） |
| 文字起こしワーカー `mika worker`（常駐、または `--once`） | 動作します |
| stdio MCP 経由の検索（全文検索＋任意のローカル ONNX 意味検索・再ランク） | 動作します |
| Claude Code / Codex の会話ログ取り込み・検索 | 動作します |
| メニューバーから録音を開始・停止 | 動作します（ソースからビルド） |
| 画面文脈（録音中の前面アプリと各画面に表示されたアプリ） | 既定 OFF。許可したアプリのタイトル取得と MCP への公開は個別に設定 |
| Mac 2 台での連携録音 | 未実装 |

CLI と録音ヘルパーのセットアップ後、リポジトリ直下で `./menubar/scripts/package-app.sh --dmg` を実行すると、`menubar/.build/` にアドホック署名の `Mika.app` と `Mika-0.3.0.dmg` ができます。起動前に `mika init --write-cli` を実行してください。接続先が未設定なら、アプリは `cli.json` の安全性を確認し、自動で接続先を保存して状態を表示します。手動で選ぶ場合は「詳細設定」の「上級者向け設定（CLI・環境変数）」を開きます。

## 詳細ガイド

- <a name="動作環境"></a>[動作環境](docs/details.ja.md#動作環境) · <a name="録音と文字起こし"></a>[録音と文字起こし](docs/details.ja.md#録音と文字起こし) · <a name="音声認識のモデルを配置する"></a>[モデル配置](docs/details.ja.md#音声認識のモデルを配置する) · <a name="録音する"></a>[録音](docs/details.ja.md#録音する) · <a name="権限"></a>[権限](docs/details.ja.md#権限) · <a name="最初のマイルストーンを試す"></a>[初回テスト](docs/details.ja.md#最初のマイルストーンを試す)
- <a name="中断された録音"></a>[中断時の復旧](docs/details.ja.md#中断された録音) · <a name="文字起こしワーカー"></a>[ワーカー](docs/details.ja.md#文字起こしワーカー) · <a name="設定ファイルとデータの置き場所"></a>[保存先](docs/details.ja.md#設定ファイルとデータの置き場所) · <a name="configtoml-の既定値"></a>[設定の既定値](docs/details.ja.md#configtoml-の既定値) · <a name="環境変数による上書き"></a>[環境変数](docs/details.ja.md#環境変数による上書き)
- <a name="mcp-で-aiclaude-などから検索する"></a>[MCP](docs/details.ja.md#mcp-で-aiclaude-などから検索する) · <a name="1-依存パッケージを準備する"></a>[依存パッケージ](docs/details.ja.md#1-依存パッケージを準備する) · <a name="2-mcp-クライアントに登録する"></a>[クライアント登録](docs/details.ja.md#2-mcp-クライアントに登録する) · <a name="提供される-mcp-ツール"></a>[ツール一覧](docs/details.ja.md#提供される-mcp-ツール) · <a name="検索の仕組みと速度"></a>[検索の仕組み](docs/details.ja.md#検索の仕組みと速度) · <a name="検索結果の-match-と-no_matchai-クライアント向けガイド"></a>[結果の読み方](docs/details.ja.md#検索結果の-match-と-no_matchai-クライアント向けガイド)
- <a name="ローカルの意味検索再ランクモデルを追加する任意"></a>[意味検索](docs/details.ja.md#ローカルの意味検索再ランクモデルを追加する任意) · <a name="導入手順4-ステップ"></a>[導入手順](docs/details.ja.md#導入手順4-ステップ) · <a name="動作確認済みの-onnx-モデルapple-silicon--fp32"></a>[検証済みモデル](docs/details.ja.md#動作確認済みの-onnx-モデルapple-silicon--fp32) · <a name="claude-code--codex-の会話ログも一緒に検索する任意"></a>[AI ログ](docs/details.ja.md#claude-code--codex-の会話ログも一緒に検索する任意) · <a name="1-取り込むファイルを-configtoml-で明示指定する"></a>[ファイル指定](docs/details.ja.md#1-取り込むファイルを-configtoml-で明示指定する) · <a name="2-ログを取り込む"></a>[取り込み](docs/details.ja.md#2-ログを取り込む) · <a name="シークレットの自動伏せ字マスキングについて"></a>[伏せ字](docs/details.ja.md#シークレットの自動伏せ字マスキングについて) · <a name="追加される-mcp-ツール"></a>[追加ツール](docs/details.ja.md#追加される-mcp-ツール)
- <a name="画面文脈"></a>[画面文脈](docs/details.ja.md#画面文脈) · <a name="既知の制限"></a>[既知の制限](docs/details.ja.md#既知の制限) · <a name="プライバシーについて"></a>[プライバシー](docs/details.ja.md#プライバシーについて) · <a name="開発コントリビュート"></a>[開発](docs/details.ja.md#開発コントリビュート) · <a name="詳しい技術仕様"></a>[技術仕様](docs/details.ja.md#詳しい技術仕様)

## ライセンス

[MIT](LICENSE)
