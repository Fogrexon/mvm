# Harness 永続シェル：設計判断（2026-11-29）

`planning/remote-harness-direction.md`（2.1.1 時点の調査）に対する、
3.0.0 時点での実装方向の決定記録である。

## 決定

- 削除済みの `mvm/session.py` は**復活させない**。git 履歴（`lane/sess` 系コミット）に参照用として残す。
- 永続シェルは**新規の軽量機構**として作る。旧ホルダーのコード復元はしない。

## 理由

旧 `session.py` は人間の対話ターミナル用（pty・detachキー・scrollback・複数クライアント・
systemd-unit per session）であり、harness の6操作に要るものは一つもない。
形状が違う物の持ち込みは、禁止している「握りつぶし fallback」と同じ匂いの
「とりあえず動く物」の持ち込みになる。

方向性文書自身も「現行 attach は socket 専用のため TCP＋トークンの新設が要る」と
書いており、そのままの流用はどちらにせよ不可だった。

## 採用案：サーバ側状態＋パイプ保持の二層

Pod 側待ち受けなしの原則は維持する。

- **bash（永続）**：ホスト側プロセスが `pct exec <vmid> -- bash` へのパイプを1本保持し、
  fork を初回1回だけにする。pty・detach・scrollback・systemd化は不要（api の子、
  切れたら作り直し）。cwd・env はサーバ側セッション状態として保持する。
  操作はトークンスコープの REST エンドポイント経由。
- **grep・glob・read・edit・write**：永続化不要。1操作＝1回の `pct exec` で完結する
  単発エンドポイントとして加法的追加する（既存 `exec` 不変、`classify()` に分類）。
- 0.69秒／回の主犯は毎回の fork と見立て、bash だけ常時パイプ化すれば
  桁違いの改善が取れる。単発系は元々1回で終わる操作なので fork 1回は許容する。

## 履歴からの流用範囲

コードの復元はしない。参照に留める：パイプの持ち方・終了検知などの実装メモ。

## 3.0.0 との関係の整理（方向性文書 §7・§9 の読み替え）

- `mvm/session.py`・`/v1/sessions`・`session_create` 雛形の参照は無効（削除済み）。
- `mvm enter` は one-shot console 化済み。再アタッチの受け皿は harness 側の新規機構が担う。
- 行番号参照（`provision.py:1288` 等）は 3.0.0 でずれている。実装着手時に取り直すこと。
- tar 配置（`agent.py`）・tar 焼き（`templates.py`）・`exec --stdin`・`classify()` default-deny・
  テンプレ痩せ方針（§6）・セキュリティ要件（§5）は有効のまま。
