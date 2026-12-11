# ハーネスの動作監視 設計書（初版）

日付: 2026-12-11 / 状態: 提案（KAIの確認待ち）

## 目的

AI見える化オフィスの主役を「ハーネス（Claude Codeがツールを呼び、権限を確かめ、部下を動かす仕組み）の動作監視」に置く。
今のオフィス画面は「誰が何をしているか」は見えるが、監視ツールとして一番知りたい次の3点が見えない。

1. **止まっているのは誰か、なぜか**（権限の確認待ち、拒否、ツールの失敗、APIエラー、長時間無反応）
2. **何がどの順で起きたか**（イベントの時系列と、各ツールにかかった時間）
3. **セッションの健康状態**（コンテキストの残り、圧縮が起きたか、モデルが切り替わったか）

## 現状（main `add8259`）

- `server.py` の `HOOK_EVENTS` で登録しているのは7種類だけ: `SessionStart` / `UserPromptSubmit` / `PreToolUse` / `PostToolUse` / `Stop` / `SubagentStart` / `SubagentStop`
- `hooks/update_state.py` はイベントを「状態・説明文・動き」に変換し、`state/agents.json` のキャラごとの `log`（直近 `MAX_LOG` 件、文字列のみ）に追記する
- 失敗・拒否・確認待ちは拾っていないため、止まっていても「作業中」のまま見える
- `PreToolUse` と `PostToolUse` の対応が取れていないので、ツールごとの所要時間が出ない

## 優先順位

| 順 | 機能 | 監視としての価値 | 規模 |
|---|---|---|---|
| 1 | 止まり・失敗の検知 | 放っておくと気づけない状態を表に出す。最も効く | 小〜中 |
| 2 | イベントタイムライン | 「何が起きたか」を後から追える。1の原因調査にも使う | 中 |
| 3 | セッションの健康状態 | 長い作業での劣化（圧縮・コンテキスト逼迫）に気づける | 中 |
| 4 | クラウドのClaudeを映す | PCのフックが届かない。別の仕組みが要る | 大（別設計） |

1〜3を順に入れ、4は1〜3が落ち着いてから別の設計書にする。

## 1. 止まり・失敗の検知

### 追加で登録するフック

Claude Codeのフック仕様（https://code.claude.com/docs/en/hooks 、2026-12-11確認）から、次を `HOOK_EVENTS` に足す。

| イベント | キャラの状態 | 画面での見せ方 |
|---|---|---|
| `PermissionRequest` | `waiting`（確認待ち） | 頭上に「？」。タブとフロアに印 |
| `Notification`（`permission_prompt` / `idle_prompt` / `agent_needs_input` / `elicitation_dialog`） | `waiting` | 同上。説明文に通知の種類 |
| `PermissionDenied` | `blocked`（拒否された） | 頭上に「✋」。説明文に拒否されたツールと対象 |
| `PostToolUseFailure` | `error`（ツール失敗） | 頭上に「！」、赤い吹き出しを数秒 |
| `StopFailure` | `error`（APIエラーで停止） | 「！」が消えずに残る。種類（rate_limit など）を表示 |
| `Interrupt` | `idle` | 説明文「中断されました」 |
| `SessionEnd` | 退勤（`offline`） | 席を外す |

### 無反応の検知

- 状態が `working` / `thinking` のまま、最後のイベントから **N分**（既定5分、設定画面で変更可）動きが無いキャラを `stalled`（無反応）として表示する
- 判定はフックでなく `server.py` 側の定期処理で行う（フックはイベントが無いと呼ばれないため）
- 長いビルドなど正当に時間がかかるツールで誤検知しないよう、`PreToolUse` が `Bash` で実行中のときは閾値を長め（既定15分）にする

### 注意を集める

- 画面上部に「要対応」バー: `waiting` / `blocked` / `error` / `stalled` のキャラを件数と一緒に並べ、押すとそのキャラのフロアへ移る
- ブラウザのタブタイトルに件数（例: `(2) AI見える化オフィス`）。デスクトップ通知は任意（設定でON）

## 2. イベントタイムライン

### 記録

- フックが受け取ったイベントを、変換前の要点ごと `state/events.jsonl` に1行ずつ追記する
- 1行の中身: `ts`（ミリ秒）/ `agent`（内部ID）/ `session_id` / `event` / `tool_name` / `tool_use_id` / `summary`（`tool_detail` の結果、先頭80文字）/ `agent_type`・`agent_id`（サブエージェント）/ `extra`（拒否理由・エラー種別・通知の種類など）
- プロンプトやツール入力の全文は保存しない（今の `sessionscan.py` と同じく先頭だけ）
- 肥大化対策: 1万行を超えたら古い半分を `state/events.1.jsonl` へ回し、それより古いものは捨てる
- `state/agents.json` とは別ファイルにし、ロックも分ける（毎秒のポーリングで読む `agents.json` を太らせない）

### 所要時間

- `PreToolUse` と `PostToolUse` / `PostToolUseFailure` を `tool_use_id` で対にして、ツールごとの所要時間を出す
- サブエージェントは `SubagentStart` / `SubagentStop` を `agent_id` で対にする

### 画面

- 右の「活動ログ」を「タイムライン」に置き換える
  - 絞り込み: キャラ / フロア / イベント種別（失敗・拒否・確認待ちだけ、など）
  - 1行: 時刻・キャラ・アイコン・要点・所要時間。失敗と拒否は色を変える
  - サブエージェントの区間は字下げして入れ子に見せる
- 取得は新しいAPI `GET /api/events?since=<ts>&agent=<id>` から差分だけ読む

## 3. セッションの健康状態

- **コンテキストの使用量**: フックの入力に使用量は無いため、全フック共通で渡される `transcript_path`（会話ログのjsonl）の末尾を読み、直近のassistantメッセージの `usage`（`input_tokens` + `cache_read_input_tokens` + `cache_creation_input_tokens`）から推定する。読むのは `Stop` と `PostToolUse` のときだけにし、末尾64KBに限る（`sessionscan.py` と同じ方式）。モデルの上限に対する割合をキャラの下にゲージで出す
- **圧縮**: `PreCompact` / `PostCompact` を登録し、圧縮中はキャラに「整理中」の動き、タイムラインに `auto` / `manual` を記録する
- **モデル切り替え**: `PostModelSwitch` を登録し、`from_model` → `to_model` をタイムラインと名札に出す

## 4. クラウドのClaude（今回は対象外）

claude.ai のクラウドセッションやこのプロジェクトのスレッドは、PCの `.claude/settings.local.json` のフックが動かないため映らない。映すには、クラウド側のフックからHubStation（Cloudflare Workers）へイベントを送り、PCのオフィスがそれを読む形が要る。認証と送信先の公開範囲を決める必要があるので、別の設計書で扱う。

## 変更するファイル（1〜3）

- `server.py`: `HOOK_EVENTS` の追加、無反応の定期判定、`GET /api/events`
- `hooks/update_state.py`: 新イベントの変換、`events.jsonl` への追記、使用量の推定
- 新規 `eventlog.py`: `events.jsonl` の追記・ローテーション・差分読み出し（`statefile.py` のロックを流用）
- `viewer/app.js` / `index.html` / `style.css`: 要対応バー、状態アイコン、タイムライン、ゲージ
- `officeconfig.py` と設定画面: 無反応の閾値、デスクトップ通知のON/OFF
- `.gitignore`: `state/events*.jsonl`

## テスト

今のrepoには自動テストが無い。この機会に `tests/` を作り、標準ライブラリの `unittest` で次を確かめる。

- `build_update` が新イベントごとに正しい状態を返す（フック入力のサンプルJSONを用意）
- `PreToolUse` と `PostToolUse` の対応付けと所要時間
- `events.jsonl` のローテーションと `since` での差分読み出し
- 無反応判定の閾値（通常5分、Bash実行中15分）
- `transcript_path` の末尾から使用量を読む処理（壊れた行・usageが無い行を飛ばす）

## 未決事項

- 無反応の既定閾値（5分 / Bash 15分）でよいか
- デスクトップ通知を既定でONにするか
- コンテキスト上限の値をモデルごとに持つか、設定画面で手入力にするか
