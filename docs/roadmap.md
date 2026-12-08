# ロードマップと設計メモ

Mika の第1弾（録音から検索までが一通りつながる最初の版）で目指す姿、進み具合、設計上の取り決めをまとめます。
現在の v0.0.1 はその途中です。使い方は [README](../README.ja.md) を参照してください。

## 第1弾で目指す姿

Apple Silicon Mac でマイクと PC 音声を常時録音し、Qwen3-ASR-1.7B-8bit（MLX）と
Silero VAD で文字起こしする。SQLite FTS5 の BM25 と ruri-v3-30m の埋め込み（任意でローカルの再ランク）で
検索し、stdio MCP に出典を返す。
メニューバーで録音中かどうか、文字起こし待ち件数、直近の本文を確認する。
録音・推論・索引・検索はローカルで行い、API キーは不要。操作はメニューバー、CLI、stdio MCP で行う。

ASR は常駐、VAD による無音スキップは ON、原音保持は 7 日が既定。ASR はアイドル解放に切替可、
保持は日数を変更でき、0 で自動削除を止められる。文字起こしは原音の削除後も残す。
複数 Mac の連携と AI 会話ログの取り込みは既定 OFF。

## 進み具合

番号は作業の単位で、以下の節でも同じ番号で参照します。

| 番号 | 作業 | 前提 | 状態 |
| --- | --- | --- | --- |
| 001 | 配布骨格、設定、DB、`status` と `doctor` | なし | 実装済み |
| 002 | 音声登録、VAD、ASR、再試行 | 001、下記の録音契約 | 実装済み。ASR と VAD は差し替え用のインターフェースとテスト用の代役まで。実モデルは未接続 |
| 003 | setup／tail／list／show、原音保持 | 002 の処理状態と録音パス | 実装済み |
| 004 | FTS＋埋め込み、stdio MCP | 003 までの本文と出典 | 実装済み。ONNX の埋め込み・再ランク、`mika index`、ベクトルのスナップショットを含む。実モデル（ONNX 版）でも動作を確認済み |
| 005 | AI 会話ログ（Claude Code と Codex の JSONL）の取り込みと検索 MCP | 004 の stdio サーバー | 実装済み |
| 006 以降 | Swift メニューバー常時録音、2 台連携 | 002 の録音契約 | 未着手 |

## 依存の扱い

| extra | 内容 | 状態 |
| --- | --- | --- |
| （なし） | 標準ライブラリだけ。開発用に `pytest`、`ruff` | 導入済み |
| `mcp` | Python MCP SDK（`mcp>=2.3,<3`。torch・transformers を引かない） | 導入済み。stdio 往復テストは本物の SDK を使う |
| `asr` | Qwen3-ASR（`mlx-audio`）と Silero VAD | 未導入。`silero-vad` は torch を引くため、ONNX ファイルを `onnxruntime` で直接読む案と比べて決める |
| `search` | `numpy`、`onnxruntime`、`tokenizers`。ruri-v3-30m の埋め込みと japanese-reranker-xsmall-v2 の再ランクを ONNX で動かす | 導入済み。torch・transformers・`sentence-transformers` は引かない（`huggingface-hub` は `tokenizers` の依存で入るが、Mika からは呼ばない） |

ASR、VAD、埋め込み、再ランクは差し替え可能なインターフェースの後ろに置き、実装は使う時に遅延 import する。
テストは実モデルに依存しない。`uv.lock` にある extra は `mcp` と `search` で、macOS arm64 の CPython 3.11〜3.14 で解決している。

## DB の版

現在の DB は `SCHEMA_VERSION = 5`。版ごとの追加は次のとおり。

| 版 | 追加したもの |
| --- | --- |
| v1 | 録音回・録音・チャンク・区間と trigram の FTS5（001） |
| v2 | 区間の埋め込み `segment_embeddings`（004） |
| v3 | AI 会話ログ `agent_messages` と trigram の FTS5（005） |
| v4 | 埋め込みを FP16 の BLOB に変換、日本語 2-gram と英数字の単語による BM25 索引、区間の `recording_id` と絶対開始時刻、検索用の索引 |
| v5 | `index_state`（`store_id`、`embedding_generation`、`generation_token`）と世代を進めるトリガー。読み取り側は SQLite のスキーマの版も照合する。v4 からの移行では区間のメタデータを再計算し、BM25 と全文検索の索引を再構築する |

テーブルや列を足す変更は版を上げ、書き込みの入口
（`open_db(read_only=False)`）で旧版を一つのトランザクションで移行する。移行に失敗したら旧版のまま残す。
読み取りの入口は移行せず、版の違いを説明付きで返す。移行のテストでは v1 の DB に本文を入れてから
新版で開き、ID・本文・FTS・`deleted_at` が残ることを確かめる。

## 検索の状況

実装済み：

- 全文検索（日本語 2-gram と英数字の単語の BM25）とベクトル検索を順位で融合し、任意でローカルの
  クロスエンコーダーで上位の固定枠を並べ替える。候補には `match`（strong・weak）、ページには `no_match` を付ける。
- 埋め込みは FP16 で SQLite に保存し、macOS では Accelerate（ctypes。追加の依存なし）で粗く絞ってから
  厳密に計算し直す。Accelerate が使えなければ Python だけで計算し、結果は同じ。
- 書き込み側（`mika index` と文字起こしワーカー）がモデルごとのスナップショット
  `<データディレクトリ>/index/vectors-<hash>.bin`（0600）を書き出し、読み取り側は読み取り専用でメモリマップして共有する。
  マップ時に中身の SHA-256 と各列の整合を確かめる。検索ごとに store ID、世代、世代トークン、SQLite の
  スキーマの版、トリガーの有無、パスがマップ時と同じ通常ファイルを指していることとサイズを確認する。
  一致しなければ SQLite の走査に戻る。スナップショットの候補も返す前に SQLite で照合する。
- ONNX のアダプタ（CPU 実行、ローカルのディレクトリだけ、遅延読み込みとアイドル解放）、`[search]` の設定、
  `mika index`、`mika doctor` のモデル確認、MCP の `session_id`・`recording_id`・`queries`。
- 合成のマイクロベンチマーク（乱数のベクトル、5 万行 × 256 次元、Apple Silicon、5 回中の最良値）では、
  検索語 1 つで SQLite の走査 43.5 ms に対しスナップショット 4.6 ms、5 つの一括検索で 52.5 ms に対し 14.5 ms。
  実モデルでの計測ではない。
- 実モデルでの確認。README に書いた ruri-v3-30m と japanese-reranker-xsmall-v2 の FP32 ONNX 版で、
  入出力の名前と形、平均プーリング、前置き、パディングを公式の PyTorch 版と照合した（埋め込みのコサイン類似度は
  0.999999 超、再ランクのロジットの差は 0.004 以内）。合成の文字起こしで `mika index` と MCP 検索も動かした。
  Apple Silicon での実測は、16 区間の索引作成が約 1.6 秒、モデル読み込み後の検索 1 回が約 27 ms、
  両モデルを読み込んだ MCP プロセスの常駐メモリが約 0.9 GB。

残っていること：

- 実録音・大規模なデータでの検索精度と速度の評価、再ランクのロジットの閾値の調整。
  合成の文字起こしでは、関係する区間でも質問の言い方によってロジットが負になり、弱い候補になる例があった。
- `asr` extra（Qwen3-ASR と Silero VAD）の追加と、文字起こしワーカーを常駐で動かす入口。
- 006 以降の Swift メニューバー常時録音。
- 2 台 Mac の連携。

## 録音側と Python 側の契約

次のローカル受け口は 002 で実装済みで、合成 WAV で確認している。006 以降の Swift 側は同じ
パス設定を子プロセスに引き継いで呼ぶ。Swift から SQLite に直接書き込まない。

1. `python -m mika.ingest start --started-at <unix-seconds>` が録音回を作成し、標準出力の
   JSON `{"session_id": 1}` で ID を返す。録音側はトラック間でこの ID を共有する。
   `start` の再送は新しい回を作る。応答を受け取れなかった録音側は、もう一度 `start` して新しい回として扱う。
2. `audio/<session-id>/` の下に 1 トラックずつ WAV を置く。PCM signed 16-bit little endian、
   16 kHz、モノラル。各ファイルの名前を一意にし、同じディレクトリの一時名へ書き、
   書込みとヘッダー確定後に最終名へアトミックに移す。確定名は上書きしない。
3. `python -m mika.ingest add --session-id <id> --track <mic|system> --started-at <unix-seconds> --path <audio-relative-path>`
   で完成ファイルを登録する。Python 側は、パスがその回の `audio/<session-id>/` の中の通常ファイルであること
   （シンボリックリンクと `..` を拒む）、WAV 形式、データ長がフレーム境界で終わることを検証し、
   長さをヘッダーから取得して recordings と 30 秒ごとの pending チャンクを同じトランザクションで登録する。
   最終チャンクは末尾までとし、長さ 0 の録音はチャンクを作らない。標準出力は JSON `{"recording_id": 1}`。
   原音が残っている間は、同じパス・メタデータの再送は同じ ID を返し、メタデータの衝突、閉じた回への新しい登録、
   有限でない時刻はエラーにする。`recordings.path` は audio からの相対パス。
   チャンクとセグメントの時刻は WAV 先頭からの秒数で、セグメントはそのチャンクの範囲内に収める。
4. 全トラックの登録後に `python -m mika.ingest end --session-id <id> --ended-at <unix-seconds>`
   で閉じる。同じ `ended_at` の再送は成功、異なる `ended_at` での再送はエラーにする。
   成功時は JSON `{"session_id": 1}` を返す。
   開閉・登録が失敗した場合は非ゼロ終了し、標準エラーで理由を返す。標準出力には JSON だけを出す。
   メニューバーの表示には `get_status` と同じ集計を基に、006 で機械読み取り用の出力を用意する。

メニューバーの遷移、マイク／PC 音声の権限と連続性、スリープ復帰、2 台連携は実機と Xcode で確認する。

## 第1弾の完了条件

- オフラインの合成入力で、音声登録、VAD と ASR の差し替え、再試行、CLI 表示、原音削除後の
  本文保持、出典付き検索、stdio の往復、AI 会話ログの既定 OFF と増分を再現できる。
- Apple Silicon Mac に事前配置した実モデルを使い、外部通信なしで入力から結果まで手動で確認する。
  短い合言葉を話し、`mika tail` で見つけ、MCP から録音 ID と秒を取得できる。
  マイクと PC 音声の両トラックを実機確認し、2 台連携は有効にした構成で別に確認する。
- メニューバーで録音状態、待ち件数、直近数行を確認できる。README に導入方法、設定、原音保持、
  録音時の同意、対応環境を記載する。

## 配布前に決めること

- PyPI の `mika` は別のプロジェクトが使っている。配布名を決めて `pyproject.toml` の `name` を変える。
  CLI 名と import 名の `mika` は残せる。
- 配布名を決めたら、README の導入手順（今はチェックアウトからの `uv sync` または `pip install '.[mcp,search]'`）も合わせて直す。
- `asr` extra を足すときは、各モデルの配布条件と取得元を README に書く。
