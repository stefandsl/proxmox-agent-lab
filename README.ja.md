# proxmox-agent-lab

[English](README.md) | [Italiano](README.it.md) | [Română](README.ro.md) | [Русский](README.ru.md) | **日本語**

専用の Proxmox VE ノードに、エージェント用デスクトップのラボを構築するインストーラーです。

ノードの root シェルにコマンドを 1 つ貼り付けると、Docker、デスクトップ実行環境、ダッシュボードを備えた VM が作成されます。
オペレーターはダッシュボードから、ブラウザー付きの Linux デスクトップを作成します。各デスクトップにはエージェントキーが 1 つあります。
そのキーを持つエージェントは、MCP を通じて自分のデスクトップだけを見て操作できます。

> **状態: 実機の Proxmox VE 9.3 ノード(ネスト構成、11/29、リリース 0.1.17)でインストールと受け入れテストに合格。
> オンデマンドコンピューターと、Ubuntu 24.04 テンプレートでのゲストエージェントを含みます。Windows テンプレートは未検証です。**
> 何が証明済みで何が未証明か: [docs/TEST-REPORT.md](docs/TEST-REPORT.md)

オペレーターガイド(イタリア語): **[README.it.md](README.it.md)**。ラボをインストールまたは運用する場合は、そこから始めてください。

## コマンド 1 つでインストール

必要なもの:

- ラボ専用の Proxmox VE ノード。バージョン 8.1 以降(9.x も可)で、root シェルにアクセスできること。
- GitHub 側の準備は不要です。リポジトリは公開されているため、トークンは要りません(1 時間に 60 回を超えてダウンロードする場合は、任意のトークンが役立ちます)。
- 新しい VM からのインターネット接続(パッケージとイメージの取得用)。

<!-- BEGIN GENERATED COMMANDS -->
リリース **0.1.20**、コミット `032317de3a7724bf851b3a222c124d99b5331792`

`bootstrap.sh` の SHA-256: `adf03f4ac6db4bdc02c264070e5da4e26ccc65316dea49a6275249f374603247`

このコマンドをノードの root シェルに貼り付けます。公開リポジトリからランチャーを取得し(トークン不要)、
ダイジェストを検証してから、対話形式の質問を開始します。プランを承認するまで、何も作成されません。

```bash
curl --fail --silent --show-error --proto '=https' --tlsv1.2 --max-redirs 0 $([ -s /root/.config/pal/github.curlrc ] && echo --config /root/.config/pal/github.curlrc) --header 'Accept: application/vnd.github.raw+json' --output /root/pal-bootstrap.sh 'https://api.github.com/repos/stefandsl/proxmox-agent-lab/contents/bootstrap.sh?ref=032317de3a7724bf851b3a222c124d99b5331792' && echo 'adf03f4ac6db4bdc02c264070e5da4e26ccc65316dea49a6275249f374603247  /root/pal-bootstrap.sh' | sha256sum --check --strict - \
  && /bin/bash -p /root/pal-bootstrap.sh --ref 032317de3a7724bf851b3a222c124d99b5331792
```
<!-- END GENERATED COMMANDS -->

このコマンドの動作:

1. 固定されたコミットの `bootstrap.sh` をダウンロードし、SHA-256 を検証します。ダイジェストが一致しなければ、何も実行されません。
2. `/root/.config/pal/github.curlrc`(イタリア語ガイドの「Credenziale」コマンドで作成する、任意の読み取り専用トークン)が
   あれば、両方のダウンロードで使用します。トークンがコマンド引数になることはありません。
3. ランチャーがリリースのペイロードをダウンロードし、ダイジェストを検証して、インストーラーを起動します。
4. インストーラーが「既定の設定を使いますか?」と尋ねます。既定値はノードから決まります: 最初の空き VMID、空き容量が最も多いストレージ、ラボ用ネットワーク。
5. プランを表示します。この時点まで VM は存在せず、ノードのネットワークも変更されていません。
6. 承認すると、VM とスタックを作成し、すべてのサービスの準備が整うまで待ち、ダッシュボードの開き方を表示します。

インベントリーファイルを使った質問なしの実行は、ガイド(第 10 章)にあります。サンプルファイルは [inventory.example.toml](inventory.example.toml) です。

## 構成要素

| 要素 | 内容 | 実行場所 |
|---|---|---|
| アプリケーション VM | Docker、デスクトップバックエンド、ラボコンソール、エージェント用エンドポイントを備えた Debian 13 | Proxmox ノード上 |
| デスクトップ | Docker コンテナー内の、ブラウザー付き Linux デスクトップ。Proxmox の VM ではありません | アプリケーション VM 内 |
| ラボコンソール | ログイン、「新しいコンピューター」、デスクトップまたはコンピューターごとのエージェントキー、起動、停止、リセット、エクスポート、削除 | アプリケーション VM 内。公開される唯一のポート |
| オンデマンドコンピューター(任意) | 利用者が用意したテンプレートから複製される、本物の Proxmox VM: Linux、Windows、Android、macOS | Proxmox ノード上、ラボ専用のプール内 |

デスクトップ実行環境は、固定コミットの [Screenbox](https://github.com/dklymentiev/screenbox) 0.16.1 に、小さなパッチを 5 つ当てたものです(`guest/patches/`)。
ラボコンソールは本プロジェクト独自のコードです。Screenbox の前段に置かれ、唯一の入口になります。

**オンデマンドコンピューター。** インベントリーに `[computers]` があると、**新しいコンピューター** ボタンで Proxmox の VM も選べます。
ノード上の小さなコントローラーが、ラボのプール内でしか操作できない Proxmox トークンを使って VM を作成します。VM の画面は
ブラウザー(noVNC)で見られ、そのエージェントキーは AI エージェントに、その VM だけのスクリーンショット、マウス、キーボードを与えます。
テンプレートとそのライセンスは利用者のものです。このハードウェアでは iOS は使えません。設計: [docs/PLAN-COMPUTERS.md](docs/PLAN-COMPUTERS.md)
状態: 実機の Proxmox VE 9.3 ノードで、Ubuntu 24.04 テンプレートを使って合格(11/29)。テンプレートのネットワークカードは
ラボのブリッジに接続されている必要があります。そうでないと、Proxmox はコントローラーによる複製を許可しません。

**ワークスペースとエージェントチャット。** **Workspace** ページには、コンピューターの一覧、そのうち 1 台のライブ画面、チャットが表示されます。
タスクを書くと、Claude モデル(Anthropic API、利用者自身のキー)が画面を見て、そのコンピューターのマウスとキーボードを
操作します。その様子はそのまま見られ、いつでも停止できます。チャットは Proxmox VM のコンピューターで使えます。コンテナーのデスクトップでは使えません。
スクリーンショットとチャットの文章は、ラボから Anthropic API へ送られます。キーはアプリケーション VM に残り、ブラウザーには渡りません。
状態: 偽のモデル API に対してフィクスチャーでテスト済み。ページは実機ノードで動作。本物のモデルでの実行はまだです。
**サイズ変更。** **Ridimensiona** で、コンピューターの CPU、RAM、ディスクを変更します。Linux のコンピューターは動作中に、再起動なしで変わります
(実機ノードの Ubuntu 24.04 で確認済み)。ほかのシステムでは、CPU と RAM は次に電源を切って入れたときに変わります。ディスクは大きくすることだけできます。

## エージェント、スクリプト、CLI

Orgo と同じように、ラボはダッシュボードからだけでなく、AI エージェントやスクリプトからも操作できます:

- **フリートキー**(ダッシュボードの「Chiavi API」セクション): キーはラボのクォータの範囲内でコンピューターを作成し、
  自分が作成したコンピューターだけを使えます。失効は即時に反映されます。
- `/fleet/mcp` の **フリート MCP**(`computer_types`、`computers_list`、`computer_create`、`computer_use` など)。同じ機能を
  `/fleet/v1` の **REST API** と、**`pal-lab` CLI**(コンソールが配布する Python ファイル 1 つ)でも使えます。
- **コンピューター操作**: すべてのコンピューターで使える画面ツール(1280x800 フレームのスクリーンショット、クリック、文字入力、キー操作など)。さらに、
  `desktop`(Vercel の [agent-desktop](https://github.com/vercel-labs/agent-desktop): アプリのアクセシビリティツリー)と、
  VM のテンプレートにラボのゲストエージェント(`guest-tools/`)がある場合は `shell` も使えます。

設計: [docs/PLAN-AGENT-API.md](docs/PLAN-AGENT-API.md)。フィクスチャーでテスト済み。Windows 用ゲストエージェントは、Windows PC 上で本物の
agent-desktop も実行しました。実機ノード上の本物の Ubuntu VM で合格。Windows VM ではまだです。

## ランチャーのコマンド

| コマンド | 動作 |
|---|---|
| (なし) | ガイドモード: いくつかの質問、プラン、そしてインストール |
| `plan` | 実行される内容を表示します。何も変更しません |
| `install --plan-id <id> --yes` | 表示されたプランをそのまま実行します |
| `status` | VM とサービスの状態。終了コード 0 は正常を意味します |
| `diagnose` | サポート用の読み取り専用レポート |
| `credentials` | 初回のログイン方法(パスワードを紛失した場合は `--reset`) |
| `acceptance` | エンドツーエンドテスト: エージェントによる操作、人による閲覧、永続性、分離、リセット |
| `rollback --mode last\|disposable\|purge` | まずプレビューし、そのプレビューの ID を指定して適用します |
| `--simulate <dir>` | シミュレートされたノードでのリハーサル。Proxmox には触れません |

終了コード: `0` 成功、`2` 入力不正、`3` 権限または認証情報、`4` 非対応のノード、`5` 変更前に中止、
`6` プロビジョニング失敗、`7` サービス未準備、`8` 完全性検証の失敗、`9` 別のインストールが実行中、
`10` ロールバック未完了。

## インストーラーの安全ルール

- プランに表示したものだけを変更します。他者の VMID、ブリッジ、ファイルには決して触れません。
- 失敗した場合は、同じコマンドをもう一度実行してください。処理を続行し、正常な部分を再利用して、残りを修復します。
- ノードの管理ネットワークをゲストに使うことはありません。ラボのブリッジは分離されており、外向きの NAT だけがあります。
- すべてのダウンロードは固定され、検証されます: ランチャー、ペイロード、クラウドイメージ、アップストリームのソース、Python パッケージ。
- 認証情報が別のホストに送られることはありません。ランチャーはリダイレクトをたどりません。
- 実機での実行が、自動的にシミュレーションへ切り替わることはありません。シミュレーションには明示的な `--simulate` オプションが必要です。
- エージェントキーは 1 つのデスクトップだけを開きます。コンソールは、別のデスクトップを指定するツール呼び出しをすべて拒否します。
- デスクトップは、他のデスクトップ、バックエンド、Docker API、ラボのネットワークへ接続を開けないように
  作られています。受け入れテストはこれをデスクトップの内側から検査します。本物の Docker(CI)と実機ノードで合格しました。

## 証拠の状態

テストレポートでは、次の用語だけを使います:

| ステータス | 意味 | 現在 |
|---|---|---|
| PASS (fixture) | プロジェクトの実コードを、シミュレートされたノードまたは偽のバックエンドに対して実行 | インストーラーエンジン、ガイドモード、ラボコンソール |
| PASS (real services) | 本物の外部サービスに対して実行 | GitHub API に対するダウンロード経路(トークンあり、なし)、CI の実行 |
| PASS (live PVE) | 本物の Proxmox ノードで実行 | インストール、受け入れテスト、ダッシュボード、再起動、アップグレード、オンデマンドコンピューター、ゲストエージェント、API キー(ネスト構成の Proxmox VE 9.3) |
| PENDING | 作成済みだが未実行 | 実機ノードでの Windows、Android、macOS テンプレート |

別ベンダーの外部審査役が 4 つのリリースをレビューし、毎回欠陥を見つけました。
記録は `docs/GAUNTLET-ROUND-1.md` から [docs/GAUNTLET-ROUND-4.md](docs/GAUNTLET-ROUND-4.md) にあります。
コードはレビュー済みであって、証明済みではないと考えてください。

## リポジトリの構成

| パス | 内容 |
|---|---|
| `bootstrap.sh` | ランチャー。確認、ダウンロード、検証、起動だけを行います |
| `pal/` | インストーラーエンジン。Python 標準ライブラリのみ: プラン、インストール、状態、診断、ロールバック、ガイドモード、シミュレーター |
| `pal/controller/` | オンデマンドコンピューター用のノードコントローラー(有効にすると、インストーラーが導入して起動します) |
| `guest/` | アプリケーション VM で動くもの: セットアップ、ファイアウォール、Compose ファイル、systemd ユニット、ラボコンソール(`guest/gateway`) |
| `lock/` | 固定されたアップストリームのリビジョンとダイジェスト |
| `release/` | 決定的なペイロードをビルドし、オペレーター用のコマンドをガイドに書き込みます |
| `releases/` | ペイロードと現行リリースの記録 |
| `tests/` | フィクスチャーテスト、偽のバックエンド、GitHub に対するダウンロードテスト |
| `guest-tools/` | ゲストエージェントと、Windows および Linux のコンピューターテンプレート用インストーラー |
| `docs/` | 設計判断、テストレポート、実機チェックリスト、レビュー記録、証拠 |

## 開発

```bash
python -W error::ResourceWarning -m unittest tests.test_engine tests.test_guided tests.test_gateway tests.test_computers \
  tests.test_controller tests.test_controller_guest tests.test_rfb tests.test_computers_console tests.test_computers_chain \
  tests.test_guest_channel tests.test_fleet tests.test_gateway_image tests.test_nofollow tests.test_docs tests.test_chat tests.test_resize
shellcheck -x -S style bootstrap.sh guest/*.sh guest-tools/linux/*.sh tests/test_distribution.sh
TOKEN_FILE=<file with a read token> bash tests/test_distribution.sh
```

コンソールのテストには `guest/gateway/requirements.lock` のパッケージが必要です。ShellCheck は 0.11.0 です。
CI(`.github/workflows/ci.yml`)は、`main` への push とプルリクエストのたびに実行されます: 全スイートと lint、Linux 上で
root として動かすランチャー、Docker 上の本物のスタックでの受け入れテストとブラウザー実行。

リリースは 2 段階です: `python release/release.py build`、コミットと push、続いて `python release/release.py commands --ref <commit>`。
2 段階目で、コミットとダイジェストが英語版、その翻訳、イタリア語ガイド、チェックリストに書き込まれます。
これらのブロックを手で編集しないでください。`tests.test_docs` が、各翻訳が英語版の構造を保っていることを検査します。

## ドキュメント

- [README.it.md](README.it.md): オペレーターガイド(イタリア語)
- [README.md](README.md)、[README.ro.md](README.ro.md)、[README.ru.md](README.ru.md): このページの英語版、ルーマニア語版、ロシア語版
- [docs/LIVE-CHECKLIST.it.md](docs/LIVE-CHECKLIST.it.md): 実機ノードでの初回実行用チェックリスト(イタリア語)
- [docs/TEST-REPORT.md](docs/TEST-REPORT.md): 何がどのレベルで証明されているか、何が未完了か
- [docs/DECISIONS.md](docs/DECISIONS.md): 設計判断と、アップストリームの実行環境で見つかった分離の欠落
- [docs/PLAN-COMPUTERS.md](docs/PLAN-COMPUTERS.md): オンデマンドコンピューター。インストーラー、コントローラー、コンソール間の取り決め
- [NOTICE.md](NOTICE.md): サードパーティーのコンポーネントとライセンス

## ライセンス

[GNU AGPL-3.0](LICENSE)。ラボがインストールしてパッチを当てる Screenbox(`guest/patches/`)と同じライセンスです。変更した
コピーをネットワーク経由で他の人に使わせる場合は、そのソースを提供しなければなりません。サードパーティーのコンポーネントには
それぞれのライセンスが適用されます([NOTICE.md](NOTICE.md))。
Screenbox は AGPL-3.0 です。利用方法と、インストーラーが適用する 5 つのパッチについては [NOTICE.md](NOTICE.md) を参照してください。
