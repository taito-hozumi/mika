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

[動作環境](docs/details.ja.md#動作環境)が整っていれば、**初期設定は最短 5 分**が目安です。ダウンロードやビルドには時間がかかる場合があります。音声認識モデル（約 2.5 GB）は別途用意します。

```sh
git clone https://github.com/taito-hozumi/mika.git
cd mika
uv sync --locked --extra mcp --extra asr        # 意味検索も使うなら --extra search を追加
swift build -c release --package-path recorder  # 録音ヘルパーをビルド
uv run mika doctor   # 動作環境・設定・モデル配置・録音の権限をチェック
uv run mika setup    # 設定ファイル・DB・音声保存ディレクトリを作成
uv run mika status   # 保存場所や待ち行列の件数を確認
```

[音声認識モデルを配置](docs/details.ja.md#音声認識のモデルを配置する)し、[録音の権限](docs/details.ja.md#権限)を確認します。まずはマイクで「青いノートの準備ができた」と話し、Ctrl+C で止めて文字起こしの完了を待ちます。

```sh
uv run mika record --rotate-seconds 10
uv run mika tail
```

両方の音声を録るには `uv run mika record --system` を使います。[MCP クライアントを接続](docs/details.ja.md#mcp-で-aiclaude-などから検索する)して「青いノートの話をしたのはいつ？」と聞いてみてください。

<a name="現在のステータスv010開発者プレビュー"></a>

## 現在のステータス（v0.2.0・開発者プレビュー）

[ロードマップ](docs/roadmap.md)

| 機能 | 現在の状態 |
| --- | --- |
| ローカル保存先・CLI（`setup` / `doctor` / `status` / `tail` / `list` / `show`） | 動作します |
| `mika record` と Swift 製の録音ヘルパーによる、マイクとシステム音声の録音 | 動作します |
| ローカルの音声認識（MLX 版 Qwen3-ASR）と発話検出（Silero VAD） | 動作します（モデルは利用者が配置） |
| 文字起こしワーカー `mika worker`（常駐、または `--once`） | 動作します |
| stdio MCP 経由の検索（全文検索＋任意のローカル ONNX 意味検索・再ランク） | 動作します |
| Claude Code / Codex の会話ログ取り込み・検索 | 動作します |
| メニューバーから録音を開始・停止 | 動作します（ソースからビルド） |
| Mac 2 台での連携録音 | 未実装 |

CLI と録音ヘルパーのセットアップ後、リポジトリ直下で `./menubar/scripts/package-app.sh --dmg` を実行すると、`menubar/.build/` にアドホック署名の `Mika.app` と `Mika-0.2.0.dmg` ができます。アプリの設定で、このリポジトリの `.venv/bin/mika` を選択してください。

## 詳細ガイド

- <a name="動作環境"></a>[動作環境](docs/details.ja.md#動作環境) · <a name="録音と文字起こし"></a>[録音と文字起こし](docs/details.ja.md#録音と文字起こし) · <a name="音声認識のモデルを配置する"></a>[モデル配置](docs/details.ja.md#音声認識のモデルを配置する) · <a name="録音する"></a>[録音](docs/details.ja.md#録音する) · <a name="権限"></a>[権限](docs/details.ja.md#権限) · <a name="最初のマイルストーンを試す"></a>[初回テスト](docs/details.ja.md#最初のマイルストーンを試す)
- <a name="中断された録音"></a>[中断時の復旧](docs/details.ja.md#中断された録音) · <a name="文字起こしワーカー"></a>[ワーカー](docs/details.ja.md#文字起こしワーカー) · <a name="設定ファイルとデータの置き場所"></a>[保存先](docs/details.ja.md#設定ファイルとデータの置き場所) · <a name="configtoml-の既定値"></a>[設定の既定値](docs/details.ja.md#configtoml-の既定値) · <a name="環境変数による上書き"></a>[環境変数](docs/details.ja.md#環境変数による上書き)
- <a name="mcp-で-aiclaude-などから検索する"></a>[MCP](docs/details.ja.md#mcp-で-aiclaude-などから検索する) · <a name="1-依存パッケージを準備する"></a>[依存パッケージ](docs/details.ja.md#1-依存パッケージを準備する) · <a name="2-mcp-クライアントに登録する"></a>[クライアント登録](docs/details.ja.md#2-mcp-クライアントに登録する) · <a name="提供される-mcp-ツール"></a>[ツール一覧](docs/details.ja.md#提供される-mcp-ツール) · <a name="検索の仕組みと速度"></a>[検索の仕組み](docs/details.ja.md#検索の仕組みと速度) · <a name="検索結果の-match-と-no_matchai-クライアント向けガイド"></a>[結果の読み方](docs/details.ja.md#検索結果の-match-と-no_matchai-クライアント向けガイド)
- <a name="ローカルの意味検索再ランクモデルを追加する任意"></a>[意味検索](docs/details.ja.md#ローカルの意味検索再ランクモデルを追加する任意) · <a name="導入手順4-ステップ"></a>[導入手順](docs/details.ja.md#導入手順4-ステップ) · <a name="動作確認済みの-onnx-モデルapple-silicon--fp32"></a>[検証済みモデル](docs/details.ja.md#動作確認済みの-onnx-モデルapple-silicon--fp32) · <a name="claude-code--codex-の会話ログも一緒に検索する任意"></a>[AI ログ](docs/details.ja.md#claude-code--codex-の会話ログも一緒に検索する任意) · <a name="1-取り込むファイルを-configtoml-で明示指定する"></a>[ファイル指定](docs/details.ja.md#1-取り込むファイルを-configtoml-で明示指定する) · <a name="2-ログを取り込む"></a>[取り込み](docs/details.ja.md#2-ログを取り込む) · <a name="シークレットの自動伏せ字マスキングについて"></a>[伏せ字](docs/details.ja.md#シークレットの自動伏せ字マスキングについて) · <a name="追加される-mcp-ツール"></a>[追加ツール](docs/details.ja.md#追加される-mcp-ツール)
- <a name="既知の制限"></a>[既知の制限](docs/details.ja.md#既知の制限) · <a name="プライバシーについて"></a>[プライバシー](docs/details.ja.md#プライバシーについて) · <a name="開発コントリビュート"></a>[開発](docs/details.ja.md#開発コントリビュート) · <a name="詳しい技術仕様"></a>[技術仕様](docs/details.ja.md#詳しい技術仕様)

## ライセンス

[MIT](LICENSE)
