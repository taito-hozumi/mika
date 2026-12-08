# mika

[English](README.md)

**Mika** は、Apple Silicon 搭載 Mac 向けのローカル音声記憶（ボイスメモリ）ツールです。会議でのメモ取りや過去の発言の確認、会話内容を整理して AI に渡す手間を最小限に抑えることを目的としています。マイクと Mac の音声を録音・文字起こししてローカルに保存し、CLI や MCP 対応の AI クライアント（Claude など）から検索できる構成を目指しています。

実行時の処理はすべて Mac 内で完結するローカル設計（API キー不要・外部通信なし）です。一方で、現時点の音声認識の精度や手軽さを踏まえると、用途によってはクラウドの文字起こし API を併用する選択肢も現実的です（作者自身も場面によっては ElevenLabs の文字起こしモデルを使い分けています）。Mika の文字起こしキューは音声認識器を差し替えられる Python API として設計しているため、完全ローカル構成にも、手元のスクリプト経由で外部 API と組み合わせた運用にも応用できます。

## 現在のステータス（v0.0.1・開発者プレビュー）

`0.0.1` は開発者向けの初期バージョンです。**常時録音と組み込みの音声認識はまだ接続されていないため、現時点では Mika 単体でマイク音声を直接文字起こしすることはできません。**

| 機能 | 現在の状態 |
| --- | --- |
| ローカル保存先・CLI（`setup` / `doctor` / `status` / `tail` / `list` / `show`） | 動作します |
| stdio MCP 経由の検索（全文検索＋任意のローカル ONNX 意味検索・再ランク） | 動作します |
| Claude Code / Codex の会話ログ取り込み・検索 | 動作します |
| 完成済み WAV の登録と文字起こしキュー | Python API として動作（音声認識器は利用側で渡す構成） |
| 組み込みの音声認識（Qwen3-ASR）と無音検出（Silero VAD） | 未実装 |
| メニューバーからの常時録音 | 未実装 |
| Mac 2 台での連携録音 | 未実装 |

現時点で試せる機能は、**ローカル保存先のセットアップ、AI 会話ログの取り込み、MCP クライアントからの検索**です。今後の計画は [ロードマップ](docs/roadmap.md) を参照してください。

第 1 マイルストーンで目指している流れは次のとおりです。

1. 「青いノートの準備ができた」といった短いフレーズを話す
2. `mika tail` で、文字起こしされた内容をすぐ確認できる
3. MCP でつないだ AI に聞くだけで、その発言を検索して引き出せる

## 動作環境

- **Apple Silicon 搭載の Mac**
- **Python 3.11 以上**（SQLite の FTS5 と trigram トークナイザーが有効なもの）
- **[uv](https://docs.astral.sh/uv/)**

開発は uv 0.11・Python 3.13 で行っており、ロックファイルは Python 3.11〜3.14 で解決できます。初回の `uv run` ではロック済みのツールを取得するため、ネットワーク接続か事前の uv キャッシュが必要です。

## クイックスタート

まずはリポジトリを取得して、環境診断と初期セットアップを行います。

```sh
git clone https://github.com/taito-hozumi/mika.git
cd mika
uv run mika doctor   # 動作環境・設定・モデル配置をチェック
uv run mika setup    # 設定ファイル・DB・音声保存ディレクトリを作成
uv run mika status   # 保存場所やキューの件数を確認
```

各コマンドの役割は次のとおりです。

- **`mika doctor`**：OS、Python、SQLite（FTS5 / trigram）、設定ファイル、検索モデルのパス、データディレクトリを診断します。問題があれば終了コード `1` で終了します（モデルを設定したのに `search` extra が入っていない場合や、パスが使えない場合も NG になります）。なお、`doctor` が見るのはモデルファイルの存在確認までで、実際にモデルを読み込んで動作確認するのは `mika index` です。
- **`mika setup`**：既定の設定ファイル（TOML）、WAL モードの SQLite DB、原音保存用ディレクトリを作成します。既存の設定やデータを壊さず何度でも再実行できます。新しく作るディレクトリは `0700`、TOML ファイルは `0600` の権限になります。
- **`mika status`**：保存先のパスを表示し、DB があれば録音中のセッション数・チャンク件数・直近の文字起こしを確認できます。
- **`mika tail` / `mika list` / `mika show <ID>`**：録音データが入ったあとに閲覧するためのコマンドです（初期状態では `No transcripts yet.` / `No recordings yet.` と表示されます）。`tail` は直近 5 件を新しい順に表示し、`list` で確認した ID を `show` に渡すと全文と原音の状態（あり・見つからない・削除済み）を見られます。
- **`mika index`**：ローカルの埋め込みモデルを使って文字起こしをベクトル化します（詳しくは [ローカルの意味検索・再ランクモデルを追加する（任意）](#ローカルの意味検索再ランクモデルを追加する任意) を参照）。

診断・閲覧系のコマンドは、DB が存在しない場合に新規作成しません。`mika` を引数なしで実行するとコマンド一覧が表示され、インストール済み環境では `python -m mika` でも実行できます。

## MCP で AI（Claude など）から検索する

Mika の主な使い方は、MCP（Model Context Protocol）サーバーとして起動し、普段使っている AI クライアントから過去の会話やログをそのまま検索させることです。

### 1. 依存パッケージを準備する

リポジトリのルートで以下を実行します。

```sh
# 全文検索だけで使う場合
uv sync --locked --extra mcp

# ローカルの埋め込み・再ランクモデル（意味検索）も使う場合
uv sync --locked --extra mcp --extra search
```

### 2. MCP クライアントに登録する

お使いの MCP クライアントの設定に、仮想環境内の `mika` を絶対パスで登録します。

```json
{
  "mcpServers": {
    "mika": {
      "command": "/absolute/path/to/mika/.venv/bin/mika",
      "args": ["mcp"]
    }
  }
}
```

- 別の DB を指定したいときは、`args` に `"--db", "/path/to/mika.sqlite3"` を追加します（省略時は設定済みのデータディレクトリを使います）。
- MCP サーバーは DB を**読み取り専用**で開きます。もし古いバージョンの DB だと表示されたら、一度 `mika setup` を実行して移行してください。

### 提供される MCP ツール

| ツール | 主な引数 | 用途 |
| --- | --- | --- |
| `search_recordings` | `query`（または `queries`）、`limit`（既定 10 / 最大 50）、`cursor`、`since` / `until`、`session_id`、`recording_id`、`dedupe_seconds` | 文字起こしを検索する |
| `read_transcript` | `recording_id`、`cursor` | 指定した録音の文字起こしを通しで読む |
| `get_context` | `recording_id`、`seconds`、`before_seconds` / `after_seconds`（既定 60 秒 / 最大 300 秒）、`all_tracks`、`cursor` | 該当箇所の前後の文脈を読む |

引数のポイント：

- **`since` / `until`**：Unix 時刻（秒）で期間を絞ります（両端を含む）。`session_id` や `recording_id` と組み合わせた場合は AND 条件になります。
- **`dedupe_seconds`**：同じ録音の中で指定秒数以内に並んだ候補を、最も順位の高い 1 件だけにまとめます（既定は `0` で無効）。
- **`queries`**：1〜5 個の検索語を同じ条件でまとめて検索できます。応答は `{"searches": [...]}` で入力順に返ります（`query` や `cursor` とは併用できません。続きを読みたい検索語だけ `query`＋`cursor` で再検索してください）。
- **`all_tracks`**：`get_context` で `true` にすると、同じ録音回の全トラックから同じ時間帯を取得します。
- **応答とページング**：各区間には区間 ID・録音 ID・録音回 ID・トラック・開始/終了秒・録音開始時刻（`recorded_at`）・本文が付きます（原音を削除したあとも本文は読めます）。1 ページあたり最大 200 区間、1 区間最大 2,000 文字、合計 40,000 文字が上限です。`truncated: true` のときは `next_cursor` を `cursor` に渡すと続きを読めます（同じ区間の続きには同じ区間 ID と `text_offset` が付きます）。検索には各クエリの先頭 1,000 文字、全文検索では正規化・重複除去後の先頭 64 語を使います。

### 検索の仕組みとスピード感

`search_recordings` は、設定に応じて最大 3 段階で候補を絞り込みます。すべて Mac の中で完結します。

1. **全文検索**：日本語の 2 文字区切り（2-gram）と英数字の単語に対する SQLite FTS5 の BM25 検索です。まず全語一致を探し、足りなければ一般的な助詞などを除いた OR 検索で補います。1 文字の日本語を含む検索語も部分一致で拾います。
2. **意味検索（埋め込みモデルを設定した場合）**：あらかじめ計算しておいた FP16 ベクトルと検索語のベクトルを内積比較します。macOS では追加依存なしで Accelerate フレームワークを使って高速に絞り込み、全文検索の結果と Reciprocal Rank Fusion（RRF）で統合します（同順位は録音開始時刻・区間 ID 順）。
3. **再ランク（再ランクモデルを設定した場合）**：上位 `rerank_candidates` 件をローカルのクロスエンコーダーで再採点します。検索語と本文が一致した候補およびロジットが正の候補を第 1 層、それ以外を第 2 層として、各層の中でスコア順に並べます。

最後に、同じ録音の中で短いほうの長さの半分以上が重なる候補は順位が高いほうだけを残します。

> **検索速度について**  
> 他ツールとの厳密な比較計測は行っていませんが、日常用途では十分実用的な応答速度で動作します。初回のベクトル作成（`mika index`）や検索モデルの初回読み込みには待ち時間が発生しますが、インデックス（スナップショット）の作成後、モデルが読み込まれた状態では軽快に応答します。省メモリのため一定時間使用しない場合はモデルを自動解放する設計（既定 300 秒）になっており、時間を空けた直後は再び読み込み時間が入ります。

#### 検索結果の `match` と `no_match`（AI クライアント向けガイド）

各候補には `match`（`"strong"` または `"weak"`）、各ページには `no_match` が付きます。全文検索で一致した候補や、再ランクでロジットが正だった候補が `"strong"` になり、再ランクなしで意味検索だけに引っかかった候補は `"weak"` になります。候補があるのに `"strong"` が 1 件もないときだけ `no_match: true` です（結果が空のときは `false`）。

MCP 経由で使う AI クライアントには、次のように振る舞わせるのがおすすめです。

- **`weak` な候補**は関係ない箇所が混ざっている可能性があるため、そのまま引用せず `get_context` で前後の文脈を確認する。
- **`no_match: true` や 0 件の結果**が出ても、音声認識の誤変換で見つからないだけのことがある。「話されていなかった」と断定せず、言い換えや時間範囲の拡大、`read_transcript` での通読を試したうえで「検索した範囲では見つからなかった」と伝える。
- 回答の根拠に使った箇所は、録音 ID と秒数を添える。

## ローカルの意味検索・再ランクモデルを追加する（任意）

意味検索（埋め込み）と再ランクはオプション機能です。設定しなければ全文検索のみで動作します。どちらのモデルも ONNX Runtime で Mac 内で動かし、**Mika がモデルを自動でダウンロードすることはありません**。

| 段階 | 既定のモデル名 | `config.toml` の設定キー |
| --- | --- | --- |
| 埋め込み（意味検索） | `ruri-v3-30m` | `search.embedding_model_path` |
| 再ランク | `japanese-reranker-xsmall-v2` | `search.reranker_model_path` |

### 導入手順（4 ステップ）

1. **`search` extra をインストールする**  
   リポジトリのルートで `uv sync --locked --extra mcp --extra search`（または `pip install '.[mcp,search]'`）を実行します。追加されるのは `numpy`・`onnxruntime`・`tokenizers` だけで、`torch` や `transformers`、`sentence-transformers` は入りません（`tokenizers` の依存で `huggingface-hub` は入りますが、Mika から呼び出すことはありません）。

2. **モデルファイルを手元に配置する**  
   下の表にある確認済みリビジョンから `onnx/model.onnx` と `tokenizer.json` を取得し（各ライセンスを確認のうえ）、モデルごとに別のフォルダへ置きます。

   ```text
   ~/models/ruri-v3-30m/
     model.onnx          （または onnx/model.onnx）
     tokenizer.json
   ```

3. **`config.toml` にパスを書いて診断する**

   ```toml
   [search]
   embedding_model = "ruri-v3-30m"
   embedding_model_path = "~/models/ruri-v3-30m"
   reranker_model = "japanese-reranker-xsmall-v2"
   reranker_model_path = "~/models/japanese-reranker-xsmall-v2"
   rerank_candidates = 30
   idle_release_seconds = 300
   ```

   設定したら `uv run mika doctor` で認識されているか確認します。

4. **インデックスを作って MCP を再起動する**  
   `uv run mika index` で既存の文字起こしをベクトル化し、スナップショットを書き出します。その後 `mika mcp` を起動（または再起動）すれば有効になります。

- パスを空にすれば、その段階だけ無効にできます（埋め込みだけ・再ランクだけの片方利用も可能です）。
- パスには実在するローカルディレクトリのみ指定でき、`org/model` のようなリモート ID は拒否します（TOML の相対パスは設定ファイル基準、環境変数の相対パスはカレントディレクトリ基準、`~/` はホーム展開）。
- `rerank_candidates` は 1〜200（既定 30）、`idle_release_seconds` は自動解放までの秒数（既定 300、`0` で解放しない）です。

### 動作確認済みの ONNX モデル（Apple Silicon / FP32）

| モデル | ONNX グラフ | トークナイザー | ライセンス |
| --- | --- | --- | --- |
| Ruri v3 30M | [`onnx-community/ruri-v3-30m-ONNX` の `onnx/model.onnx`](https://huggingface.co/onnx-community/ruri-v3-30m-ONNX/blob/1b41a27f31213fc55a9c4653c067770e39406408/onnx/model.onnx) | [`cl-nagoya/ruri-v3-30m` の `tokenizer.json`](https://huggingface.co/cl-nagoya/ruri-v3-30m/blob/24899e5de370b56d179604a007c0d727bf144504/tokenizer.json) | Apache-2.0 |
| Japanese Reranker XSmall v2 | [`hotchpotch/japanese-reranker-xsmall-v2` の `onnx/model.onnx`](https://huggingface.co/hotchpotch/japanese-reranker-xsmall-v2/blob/de99fd2f16c7b5df1df1bcc1d9ad2c16d88ce93a/onnx/model.onnx) | [同じリビジョンの `tokenizer.json`](https://huggingface.co/hotchpotch/japanese-reranker-xsmall-v2/blob/de99fd2f16c7b5df1df1bcc1d9ad2c16d88ce93a/tokenizer.json) | MIT |

日本語の例文で確認したところ、Ruri のベクトルは公式 PyTorch 版とのコサイン類似度が 0.999999 超、再ランクのロジットは PyTorch 版 CrossEncoder との差が 0.004 以内でした。なお、関連する区間でもモデル特性上ロジットが負になり `"weak"` として返ることがあります。

## Claude Code / Codex の会話ログも一緒に検索する（任意）

音声だけでなく、ローカルにある AI コーディングエージェントとの会話ログ（JSONL）も取り込んで MCP から検索できます。

### 1. 取り込むファイルを `config.toml` で明示指定する

```toml
[agent_logs]
enabled = true
claude_code = true
claude_code_paths = ["selected/claude.jsonl"]
codex = true
codex_paths = ["selected/codex.jsonl"]
```

相対パスは `config.toml` のあるディレクトリ基準、`~/` はホームディレクトリに展開されます。

### 2. ログを取り込む

```sh
uv run mika import-agent-logs
```

- 明示的に指定したファイルだけを読み込み、元のファイルは変更しません。
- 書き込み途中の末尾行（改行なし）は改行が確定したあとに取り込みます。1 行の上限は改行込み 8 MiB で、超過した行はスキップします（Codex の場合は別の会話に混ざらないよう、次の有効な `session_meta` までスキップします）。未対応の行やテキスト以外のブロックは件数だけ報告し、内容は出力しません。
- 対応する UTF-8 JSONL 形式は [合成フィクスチャ](tests/fixtures/agent_logs/) でテストしています。

| ソース | 読み込む対象 |
| --- | --- |
| Claude Code | `sessionId`・`uuid`・`timestamp` を持つ `user` / `assistant` 行（`message.content` の文字列または `text` ブロック） |
| Codex | `payload.id` を持つ rollout の `session_meta` と、それに続く時刻付きの `response_item`（`payload.type = "message"` で `user` / `assistant` の `input_text`・`output_text` ブロック。`payload.id` がない場合は時刻・役割・伏せ字後の本文から安定 ID を生成） |

### シークレットの自動伏せ字（マスキング）について

保存・インデックス化する前に、PEM 秘密鍵、よくある形式のトークン、Bearer / Basic 認証情報、`password`・`secret`・`token`・`api_key`・`authorization`・`cookie` などを含むキーの値（`x-api-key`、`GITHUB_TOKEN` 等）、`--password` 等の長い CLI オプション値、`.netrc` のパスワード欄、`Cookie` / `Set-Cookie` ヘッダー値、URL 内のパスワード（`https://user:[REDACTED]@host/`）を自動で伏せ字にします（`max_tokens` や `token_count` のような件数パラメータは残します）。パスや秘密情報を含んでいた出典項目も中身の見えない ID に置き換えます。

ただし、伏せ字はパターン照合で行っているため、**未知の形式の秘密情報はそのまま保存され、MCP クライアントに返る可能性があります**。取り込むファイルは必ず自分で確認したうえで選んでください。

### 追加される MCP ツール

`agent_logs.enabled = true` にして `mika mcp` を起動・再起動すると、次の 2 つのツールが追加されます。

| ツール | 引数 |
| --- | --- |
| `search_agent_logs` | `query`、`limit`（既定 10 / 最大 50）、`cursor` |
| `read_agent_session` | `source`（`claude_code` または `codex`）、`conversation_id`、`cursor` |

- ページング上限や `truncated` / `next_cursor` / `text_offset` の扱いは文字起こし検索と同じです。
- ソースを `false` にすると、すでに取り込んだ発言もツールから見えなくなります。`paths` からファイルを外した場合は以後の取り込みだけが止まり、取り込み済みの発言はソースが有効なあいだ引き続き検索できます。

## 設定ファイルとデータの置き場所

設定ファイルとデータディレクトリは、次の優先順で決まります。

| 対象 | 参照の優先順 |
| --- | --- |
| 設定ファイル | `MIKA_CONFIG` → `$MIKA_HOME/config.toml` → `$XDG_CONFIG_HOME/mika/config.toml` → `~/.config/mika/config.toml` |
| データディレクトリ | `MIKA_DATA_DIR` → `$MIKA_HOME/data` → `$XDG_DATA_HOME/mika` → `~/.local/share/mika` |

データディレクトリには `mika.sqlite3`（DB）、`audio/`（原音）、`index/`（ベクトルのスナップショット）を保存します。新しく作るディレクトリと DB は所有者のみアクセス可能にし、既存ファイルの権限は変更しません。設定ファイルが無い場合は既定値で動き、未知のキーや不正な値はエラーになります。

DB のスキーマ移行は、`setup`・`index`・`import-agent-logs` のような書き込み系コマンドが 1 トランザクションで安全に行います（失敗時は元のバージョンのまま）。読み取り系コマンドと MCP サーバーは自動で移行せず、移行手順を案内します。

### `config.toml` の既定値

`[asr]` と `[vad]` は文字起こしワーカー API が参照します。`[dual_mac]` は将来の予約枠です。

```toml
audio_retention_days = 7

[asr]
model = "Qwen3-ASR-1.7B-8bit"
residency = "resident"
idle_release_seconds = 60

[vad]
enabled = true
threshold = 0.5

[search]
embedding_model = "ruri-v3-30m"
embedding_model_path = ""
reranker_model = "japanese-reranker-xsmall-v2"
reranker_model_path = ""
rerank_candidates = 30
idle_release_seconds = 300

[agent_logs]
enabled = false
claude_code = false
codex = false
claude_code_paths = []
codex_paths = []

[dual_mac]
enabled = false
peer_name = ""
```

- **`audio_retention_days`**：録音終了から指定日数が経ち、文字起こしが完了した原音 WAV をワーカーが自動削除します（`0` で無効）。文字起こし本文は残ります。安全のため、`audio/` 配下にシンボリックリンクを含む原音は削除対象から外します。
- **`asr.residency`**：16 GB Mac などでメモリを節約したいときは `"release_when_idle"` にすると、アイドル時間後に ASR モデルを解放します。

### 環境変数による上書き

環境変数は `config.toml` や既定値より優先されます（真偽値は `true` / `false`、モデルパスを空文字にするとその段階を無効化）。

| 環境変数 | 対応する TOML キー |
| --- | --- |
| `MIKA_ASR_MODEL` | `asr.model` |
| `MIKA_ASR_RESIDENCY` | `asr.residency` |
| `MIKA_ASR_IDLE_RELEASE_SECONDS` | `asr.idle_release_seconds` |
| `MIKA_VAD_ENABLED` | `vad.enabled` |
| `MIKA_AUDIO_RETENTION_DAYS` | `audio_retention_days` |
| `MIKA_EMBEDDING_MODEL` | `search.embedding_model` |
| `MIKA_EMBEDDING_MODEL_PATH` | `search.embedding_model_path` |
| `MIKA_RERANKER_MODEL_PATH` | `search.reranker_model_path` |
| `MIKA_AGENT_LOGS_ENABLED` | `agent_logs.enabled` |

## プライバシーについて

- Mika 本体は実行時にネットワーク通信を行わず、録音・文字起こし・ベクトル化・検索をすべて Mac の中で処理する設計です。テストも合成データのみを使います。
- 会話を録音する際は、必ず参加者の同意を得て、お住まいの地域の法令を守ってください。
- MCP で接続する AI クライアントがクラウドモデル（Claude 等）を使っている場合、検索で返された文字起こし本文はそのサービスへ送信されます。また、文字起こし器としてクラウド API（ElevenLabs 等）を自分で組み込む場合も音声が外部へ送られます。利用する外部サービスのデータの扱いを確認したうえで運用してください。

## 開発・コントリビュート

```sh
uv sync --locked --extra mcp
uv run pytest
uv run ruff check .
uv run ruff format --check .
```

テストは合成データと一時ディレクトリのみを使います。ローカル検索モデル関連も含めて試す場合は `--extra search` を足してください。AI コーディングエージェント向けのルールは [AGENTS.md](AGENTS.md) にまとめています。

バグ報告や小さな修正・ドキュメント改善の Issue / Pull Request は歓迎します。現在は初期の開発フェーズのため、大きな機能追加や設計変更を検討される場合は、先に Issue でご相談ください。

## 詳しい技術仕様

通常の利用では意識する必要のない内部仕様です。必要に応じて開いて参照してください。

<details>
<summary>モデルの入出力条件とエラー時のフォールバック</summary>

- **入力**：`input_ids`・`attention_mask`・任意で `token_type_ids` を受け取り、本文は最大 512 トークンで切り詰めます。
- **埋め込みモデルの出力**：最初の出力は `[batch, dim]` または `[batch, tokens, dim]`（後者は attention mask で平均プーリング）。ruri-v3 の仕様に合わせて、検索クエリには `検索クエリ: `、文字起こしには `検索文書: ` を先頭に付け、L2 正規化してから FP16 で保存します。
- **再ランクモデルの出力**：クエリと文書のペアごとに生のロジット 1 つ（`[batch]` または `[batch, 1]`）。
- **推論設定**：ONNX Runtime の CPU 実行プロバイダーを使い、intra-op スレッド 2・inter-op スレッド 1・CPU メモリアリーナ無効で動かします。入力は長さ順にソートして 4 件ずつバッチ処理し、非有限値（NaN / Inf）の出力は拒否します。
- **遅延読み込みとフォールバック**：モデルは最初に使うタイミングで読み込みます。埋め込みの読み込みやクエリ変換に失敗した場合は全文検索のみで返し、再ランクに失敗した場合は第 1 段階の順位のまま返します。読み込みに失敗した段階はそのプロセス中だけ無効化され、保存済みのベクトルは消えません。
- **起動時チェック**：`mika index` は埋め込みモデルだけを読み込みます。`mika mcp` は起動時にディレクトリや依存が不足している段階があれば標準エラーへ 1 行ずつ警告を出し、使える段階だけで検索を続けます（どちらも使えなければ全文検索のみ）。ファイルが揃っていても中身が壊れている場合は起動チェックと `doctor` を通過し、初回ロード時に失敗してフォールバックするため、早めに確認したいときは `mika index` を実行してください。

</details>

<details>
<summary>インデックス作成（<code>mika index</code>）とモデル指紋の仕組み</summary>

- `mika index` は、設定した `embedding_model` に対して未計算の区間をベクトル化し、スナップショットを書き出します。DB 未作成・パス未設定・モデル読み込み失敗・ベクトル化できない区間がある場合は終了コード `1` で終了します。
- 既存データを守るため、インデックスに触れる前にモデルを読み込んでテスト文のベクトル化を確かめます。壊れたモデルを指定しても既存のベクトルが消えることはありません。
- DB へ書き込む `mika index` と文字起こしワーカーは同時に 1 つだけ実行できます（2 つ目はメッセージを出して終了）。新しい文字起こしが増えたら再実行するか、埋め込みローダーを渡したワーカーに更新を任せます。
- ワーカー・`mika index`・`mika mcp` は共通の埋め込みモデルキー `名前@指紋`（例：`ruri-v3-30m@<16 桁の 16 進数>`）で整合性を管理します。
- 指紋は `model.onnx`、`tokenizer.json`、および `model.onnx` と同じディレクトリ配下のファイルすべてから計算します（ONNX の外部データファイル名が任意のため）。ただし、他の `.onnx` ファイル、`.git` や `.DS_Store` などの隠しファイル、README・LICENSE は除外します。シンボリックリンクは ONNX Runtime と同様にたどります。ハッシュ計算を速くするため、設定パスには ONNX 版だけを置いたディレクトリを指定してください。
- ファイルを差し替えると指紋が変わり、再起動または `mika index` で新しいモデル向けにベクトルを作り直します。古いベクトルは、新しいモデルが最初のバッチを書き込むまで保持されます。

</details>

<details>
<summary>ベクトルのスナップショットとマイクロベンチマーク</summary>

- 書き込み側（`mika index` と文字起こしワーカー）は、DB と同じデータディレクトリ内の `index/vectors-<hash>.bin` に読み取り専用のベクトルバイナリをアトミックに書き出します（ファイル権限 `0600`、ディレクトリ権限 `0700`）。`<hash>` は埋め込みモデルキーから算出します。
- 読み取り側（`mika mcp` など）はこれを読み取り専用でメモリマップ（`mmap`）して共有します。マップ時にペイロード全体の SHA-256 と各列の整合性を検証し、検索のたびに store ID・埋め込み世代・世代トークン・SQLite スキーマ版・更新用トリガーの存在・同一通常ファイルかつ同サイズであることを DB と照合します。
- スナップショットから得た候補は、返す前に SQLite 側でも再確認します。スナップショットが無い・古い・壊れている場合は自動的に無視し、SQLite を走査して同じ結果を返します。ファイルはいつでも削除でき、`mika index` で再生成できます。
- **合成マイクロベンチマーク**（乱数ベクトル、50,000 行 × 256 次元、Apple Silicon、5 回中の最良値）：検索語 1 件で SQLite 走査 **43.5 ms** → スナップショット **4.6 ms**、検索語 5 件の一括検索で **52.5 ms** → **14.5 ms**（※実モデルや実会話の計測値ではなく、ベクトル走査部分のみの参考値です）。

</details>

## ライセンス

[MIT](LICENSE)
