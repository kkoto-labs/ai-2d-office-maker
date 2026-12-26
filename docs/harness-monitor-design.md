# ハーネスの動作監視 設計書（初版）

日付: 2026-12-11（2026-12-12 監視対象の優先を反映） / 状態: 採用・実装済み（KAIが 2026-12-12 に承認）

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

## 監視の対象（2026-12-12 KAI指定）

| 優先 | 対象 | 取り方 | 見える範囲 |
|---|---|---|---|
| A（ベスト） | オフィスから起動し、オフィスでやり取りするセッション | オフィスのフック（`.claude/settings.local.json`） | すべて（失敗・拒否・確認待ち・圧縮・所要時間） |
| B | 既存のターミナルやClaudeデスクトップアプリのセッション | 会話ログ `~/.claude/projects/**/*.jsonl` の末尾（今の「ロビー」を拡張） | 失敗・拒否・圧縮・使用量・無反応。確認待ちは推定 |
| B+（任意） | 同上 | ユーザー全体の設定 `~/.claude/settings.json` に監視用フックを足す | Aと同じ |

- Aが主役。指示ボックスからやり取りし、そのまま監視する。下の1〜3はまずAで作る
- Bは同じ画面・同じ「要対応」バーに並べる。フックが無いので会話ログから読み取る（後述「Bの取り方」）
- B+は全セッションの挙動に関わる設定を書き換えるため既定はOFF。設定画面のスイッチでONにしたときだけ書き込み、OFFで元に戻す

## 優先順位

| 順 | 機能 | 監視としての価値 | 規模 |
|---|---|---|---|
| 1 | 止まり・失敗の検知（A、続けてB） | 放っておくと気づけない状態を表に出す。最も効く | 小〜中 |
| 2 | イベントタイムライン（A・B） | 「何が起きたか」を後から追える。1の原因調査にも使う | 中 |
| 3 | セッションの健康状態（A・B） | 長い作業での劣化（圧縮・コンテキスト逼迫）に気づける | 中 |
| 4 | B+：全体フックの任意導入 | Bの推定を確実な検知に置き換える | 小 |
| 5 | クラウドのClaudeを映す | PCのフックが届かない。別の仕組みが要る | 大（別設計） |

1〜4を順に入れ、5は落ち着いてから別の設計書にする。

## Bの取り方（既存セッションの監視）

`sessionscan.py` は今、各会話ログの「最後の1件」だけを見てロビーに出している。これを「前回読んだ位置から末尾まで」を毎回読む形に変え、記録の種類ごとに次のイベントへ読み替える。読み替えた結果はAと同じ `state/events.jsonl` に書くので、タイムラインと要対応バーはA・Bで共通になる。

| 会話ログの記録 | 読み替えるイベント |
|---|---|
| `user` の文字列メッセージ | 指示の受け取り（`UserPromptSubmit` 相当） |
| `assistant` の `tool_use` | ツール開始（`PreToolUse` 相当。`id` を `tool_use_id` に） |
| `user` の `tool_result`（`is_error` なし） | ツール完了（`PostToolUse` 相当） |
| `user` の `tool_result`（`is_error: true`） | ツール失敗。本文が権限による拒否なら拒否として扱う |
| 圧縮の境界を示す `system` 記録 | 圧縮（`PostCompact` 相当） |
| `assistant` の `usage` | コンテキスト使用量 |
| `tool_use` の後に結果が来ないまま一定時間 | 「確認待ちか長い実行中」（推定。B+なら確実に分かる） |
| ファイルの更新がN分無い | 無反応 |

- 読んだ位置（セッションごとのバイト位置）は `state/scan_offsets.json` に持ち、ファイルが縮んだら先頭から読み直す
- 会話ログの形式は公開仕様ではないため、知らない記録は読み飛ばし、読み替えは1か所（`sessionscan.py`）に閉じ込める。KAIのPCの実ログ（ターミナル版とデスクトップアプリ版の両方）で記録の種類を確認してから実装する
- 今の「ロビー」は「迎え入れ」（オフィスの社員にする）機能があるので残し、監視の表示だけAと揃える。迎え入れたセッションは次の指示からAとして扱われる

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
- 判定は画面側（`viewer/app.js` の `displayState`）で、最後の更新時刻からの経過で行う（フックはイベントが無いと呼ばれないため。サーバーに定期処理を足すより単純）
- 長いビルドなど正当に時間がかかるツールで誤検知しないよう、`PreToolUse` が `Bash` で実行中のときは閾値を長め（既定15分）にする

### 注意を集める

- 画面上部に「要対応」バー: `waiting` / `blocked` / `error` / `stalled` のキャラを件数と一緒に並べ、押すとそのキャラのフロアへ移る
- ブラウザのタブタイトルに件数（例: `(2) AI見える化オフィス`）。デスクトップ通知は任意（設定でON）

## 2. イベントタイムライン

### 記録

- フックが受け取ったイベントを、変換前の要点ごと `state/events.jsonl` に1行ずつ追記する
- 1行の中身: `ts`（ミリ秒）/ `agent`（内部ID）/ `session_id` / `event` / `tool_name` / `tool_use_id` / `summary`（`tool_detail` の結果、先頭80文字）/ `agent_type`・`agent_id`（サブエージェント）/ `extra`（拒否理由・エラー種別・通知の種類など）
- プロンプトやツール入力の全文は保存しない（今の `sessionscan.py` と同じく先頭だけ）
- 肥大化対策: 2MBを超えたら `state/events.1.jsonl` へ回し、それより古いものは捨てる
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

## 4. B+：全体フックの任意導入

- 設定画面に「ターミナル・デスクトップアプリのセッションもフックで監視する」スイッチを置く
- ONにすると `~/.claude/settings.json` の `hooks` に、オフィスの `hooks/update_state.py` を呼ぶ項目を足す。既存の項目は消さず、オフィスが足した項目には目印（コマンドに `--office-monitor`）を付けて、OFFでそれだけを取り除く
- 書き込む前に元のファイルを `state/settings.json.bak` に控える
- オフィスの社員でないセッションのイベントは、キャラを書き換えずに `events.jsonl` にだけ書き、ロビーの行に反映する（今の `resolve_agent` が `None` を返す経路）
- フックはファイルに1行追記するだけにし、オフィスが起動していなくても他のセッションを遅くしない（目安 50ms 以内、失敗しても何もせず終わる）

## 追加: スキル一覧（2026-12-12 KAI要望）

「今動いているClaudeが認識しているスキル」をセッションごとに見られるようにする。

- `skills.py` が、Claude Code と同じ読み込み元・優先順位（https://code.claude.com/docs/en/skills ）でファイルからスキルを集める。組織 > 個人 > プロジェクト（作業フォルダから repo ルートまで）、追加フォルダは同名なら `/<フォルダ名>:<名前>`、プラグインは `/<プラグイン名>:<名前>`、claude.ai 同期は手元の同名に譲る、旧来のコマンドは同名のスキルに譲る
- `GET /api/skills?agent=<ID>` / `?session=<ID>`。オフィスの社員はワークスペースから作業フォルダと `--add-dir` を、ロビーは会話ログの `cwd` を使う
- 使用回数は時系列の `Skill` ツールの呼び出しから数える
- 出せないもの: Claude Code に組み込みのスキル（ファイルが無い）、入れ子のスキル（そのフォルダを触ったときに初めて読まれる）、ロビーのセッションに渡された `--add-dir`

## 追加: Codex（2026-12-26 KAI要望）

ClaudeとCodexの動きを同じ画面で見たい。Codex CLI も1セッションを1つの jsonl（`~/.codex/sessions/YYYY/MM/DD/rollout-*.jsonl`）に書き続けるので、ロビーと同じ方法で読む。

- `codexlog.py` が記録を Claude と同じイベント名に読み替える（`function_call` / `custom_tool_call` → PreToolUse、出力の `exit_code` が0以外 → PostToolUseFailure、承認を断った出力 → PermissionDenied、`exec_approval_request` → PermissionRequest、`task_complete` → Stop、`turn_aborted` → Interrupt、`compacted` → PostCompact、`token_count` → コンテキスト使用量）
- ロビーでは「Claude」「Codex」の札で見分ける。タイムラインも同じ欄に並ぶ
- スキル一覧は Codex の読み込み元（https://learn.chatgpt.com/docs/build-skills ）: 作業フォルダから repo ルートまでの `.agents/skills`、`~/.agents/skills`、`~/.codex/skills`（旧）と同梱の `.system`。`config.toml` の `[[skills.config]] enabled = false` は「無効」と出す。Codex はスキルを使うとき SKILL.md をシェルで読むので、その読み取りを使用回数とする
- 任意で `~/.codex/hooks.json` にフックを足せる（https://learn.chatgpt.com/docs/hooks ）。Codex は書き足したフックを `/hooks` で信頼するまで動かさないので、ONにしたあと一度 Codex で `/hooks` を開く

## 5. クラウドのClaude（今回は対象外）

claude.ai のクラウドセッションやこのプロジェクトのスレッドは、PCの `.claude/settings.local.json` のフックが動かないため映らない。映すには、クラウド側のフックからHubStation（Cloudflare Workers）へイベントを送り、PCのオフィスがそれを読む形が要る。認証と送信先の公開範囲を決める必要があるので、別の設計書で扱う。

## 変更するファイル（1〜4）

- `server.py`: `HOOK_EVENTS` の追加、`GET /api/events`、B+のスイッチ（全体設定への追加と取り外し）、書き込み系APIの送信元チェック（別サイトから localhost へPOSTさせる攻撃の対策）
- `hooks/update_state.py`: 新イベントの変換、`events.jsonl` への追記、使用量の推定
- `sessionscan.py`: 差分読み込みと、会話ログの記録からイベントへの読み替え（B）
- 新規 `eventlog.py`: `events.jsonl` の追記・ローテーション・差分読み出し（`statefile.py` のロックを流用）
- 新規 `transcript.py`: 会話ログの読み方（使用量、差分読み込み、イベントへの読み替え）を1か所に集める
- 新規 `globalhooks.py`: 全体設定へのフックの足し外し
- 新規 `skills.py`: セッションが認識しているスキルの組み立て
- 新規 `codexlog.py`: Codex の会話ログの読み方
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
- 会話ログからの読み替え（ツール開始・完了・失敗・拒否・圧縮）と、差分読み込みの位置管理（ファイルが縮んだ場合を含む）
- 全体フックの追加と取り外しで、既存の項目が残ること

## 未決事項

- 無反応の既定閾値（5分 / Bash 15分）でよいか
- デスクトップ通知を既定でONにするか
- コンテキスト上限の値をモデルごとに持つか、設定画面で手入力にするか
- B+（全体フック）をいつONにするか。既定はOFF
