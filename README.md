# Proton Pass 重複整理

Windows 向けの日本語アプリです。登録可能ドメインとメールアドレスまたはユーザー名が一致するログインをまとめて確認できます。

## 起動

1. Windows 用の **ProtonPassDuplicateManager.exe** を開きます。exe は同梱データを含む単体ファイルです。
2. **サンプル** を開いて操作を試せます。実データへの接続は発生しません。

ソースから起動する場合は Python 3.10 以降を用意し、**起動.cmd** を開きます。VS Code の PowerShell ではこのフォルダで `py -3 app.py` を実行します。

## 操作

1. ライブでは中央の保管庫・フォルダを選ぶと、その場所の重複項目が左側に並びます。オフラインでは全候補を表示します。左側の項目を選び、右側でタイトル、現在の保管庫、移動先、パスキー、メール、ユーザー名、元 URL のホストを比較します。
2. 残す行を選んで **残す** を押します。処理したい行を選び、ライブでは **ゴミ箱候補**、オフラインでは **除外候補** を押します。Ctrl / Shift で複数選択でき、**保留** で指定を取り消せます。
3. **適用** で選択内容を確認します。ゴミ箱候補を含む各グループで、少なくとも 1 件を明示的に **残す** にしてください。同じ項目が複数のグループに出る場合、選択はすべての表示に反映されます。
4. ライブではフォルダ移動予定とゴミ箱候補を一つの確認画面にまとめます。最後に **適用** を押すと両方を実行し、状態を確認します。オフラインでは選択を照合結果 CSV に保存します。

ライブでは中央の **移動先** タブへ左側の項目をドラッグすると移動予定に加わり、自動で **残す** 扱いになります。行き先は **移動先** 列に表示され、**適用** するまでは保管庫を変更しません。

`mail.google.com` と `accounts.google.com` は `google.com` に、`sellercentral.amazon.co.jp` は `amazon.co.jp` にまとめます。同梱の Public Suffix List を実行時に読みます。複合サフィックスと民間サフィックスに対応し、別テナントの `one.github.io` と `two.github.io` は別扱いです。同一項目の複数 URL は各組で 1 件と数えます。メールのドメイン部分だけ大文字小文字を吸収します。同じユーザー名を使う別アカウントも候補になり得るため、行ごとに内容を比較してください。

## オフライン

Proton Pass の **設定 → エクスポート** から出力した CSV、非暗号化 ZIP 内の `data.json`、またはその JSON 単体を読み込めます。ZIP は JSON のみをメモリ内で読み、添付ファイルは展開しません。暗号化 PGP はアプリの対象外です。元データを保持したまま照合結果を別の CSV に保存します。照合結果はレビュー用で、Proton Pass へ取り込むデータではありません。

- **パスキー** は JSON の配列や対応した CLI 出力から「あり」「なし」を表示します。情報を取得できない行は「不明」です。標準 CSV でパスキー情報が欠ける場合は JSON かライブを使用してください。独自 CSV の `has_passkeys` / `has_passkey` 列（true/false、yes/no、1/0）や `passkey_count` 列も使用できます。
- パスワード、メモ、2FA、パスキーの中身、URL のパスやクエリを結果に出力しません。エクスポート元ファイル自体には機密情報が含まれるため、実データは同期外のローカルフォルダで扱ってください。

[Proton Pass 公式エクスポート手順](https://proton.me/support/pass-export)

## ライブ接続

1. [Proton 公式の Windows CLI](https://protonpass.github.io/pass-cli/get-started/installation/) をインストールし、PowerShell で `pass-cli --version` を実行します。
2. 同じ Windows ユーザーの PowerShell で `pass-cli login` を実行し、表示された URL をブラウザで開いて Proton にログインします。ブラウザ認証は 2FA、SSO、セキュリティキーに対応します。
3. PAT を使う場合は対応プランで通常の Personal Access Token を作成し、対象の保管庫と必要な権限を指定します。参照には閲覧権限、書き込みにはその操作が許された権限が必要です。トークンはチャットやコマンド引数に入力せず、ローカル PowerShell で次を実行します。

```powershell
$passTokenInput = Read-Host 'Proton Pass personal access token' -AsSecureString
try {
    $env:PROTON_PASS_PERSONAL_ACCESS_TOKEN = [System.Net.NetworkCredential]::new('', $passTokenInput).Password
    pass-cli login
} finally {
    Remove-Item Env:PROTON_PASS_PERSONAL_ACCESS_TOKEN -ErrorAction SilentlyContinue
    $passTokenInput.Dispose()
}
```

4. アプリを起動し **ライブ読込** を選びます。CLI のローカルセッションで参照できる保管庫が対象です。PAT に単品だけを共有した場合や AI エージェント用トークンは、このアプリのライブ処理の対象外です。終了後は必要に応じてローカルで `pass-cli logout` を実行します。

[ローカル認証の仕様](https://protonpass.github.io/pass-cli/commands/login/)  
[PAT の権限とセッション](https://protonpass.github.io/pass-cli/get-started/configuration/)  
[Proton Pass の開発者向け機能](https://proton.me/pass/developer-features)

ライブ通信は公式 CLI と Proton の間で発生します。アプリは独自の外部 API やクラウド処理を使いません。新しい CLI ではログインの URL・識別情報・パスキーの有無を取得するために `item list --show-secrets --output json` を実行します。この返答には機密情報も含まれるため、ローカルのメモリ内で処理し、画面・レポート・ログへの出力は必要な項目に絞っています。

[Proton 公式の CLI ソース（一覧出力）](https://github.com/protonpass/pass-cli/blob/main/pass-cli/src/commands/item/list.rs)

### ゴミ箱と復元

ライブで選んだログインは保管庫 ID と項目 ID で指定します。直前に対象と残す項目を再照合し、操作後は元の状態一覧から消え、移動先の状態一覧に現れたことを確認します。確認できない時点で一括処理を止め、確認済みの件数を表示します。**ライブのゴミ箱** を開き、復元したい項目を選んで **選んだ項目を復元** を実行します。公式 Proton Pass アプリのゴミ箱からも確認・復元できます。完全削除の操作はありません。

[Proton 公式のゴミ箱・復元コマンド一覧](https://github.com/protonmail/webclients/blob/main/applications/pass/public/assets/agent-instructions.md)  
[Proton Pass Windows アプリのゴミ箱](https://proton.me/support/how-to-use-proton-pass-desktop-app)

### 残す項目の保管庫・フォルダを変更する

ライブで **残す** を指定した行を 1 件選び、**残す項目の移動先…** を開きます。保管庫とフォルダまたは保管庫の直下を指定し、確認して実行します。別の保管庫ではアクセスできるメンバーが変わる場合があります。別保管庫内のフォルダへ移す場合、最初に保管庫の直下へ移し、新しい項目 ID を確認してからフォルダへ移します。第二段階だけが失敗した場合は、確認済みの保管庫を表示します。移動後は **ライブ読込** で再取得して選択をやり直します。

[保管庫とフォルダへの移動仕様](https://protonpass.github.io/pass-cli/commands/item/#move)  
[フォルダ一覧の仕様](https://protonpass.github.io/pass-cli/commands/folder/)

## 検証とサフィックス一覧

`py -3 -m unittest -v` で、合成 CSV、合成の ZIP、Windows GUI の操作、模擬 CLI へのゴミ箱移動・復元・保管庫移動・中断時の処理を検証できます。実保管庫を使うテストは行っていません。CLI の対応範囲は起動時の実行ファイルではなく、ライブ読込時に確認します。

同梱の `public_suffix_list.dat` は Java ランタイム同梱版の固定スナップショットです。上流のソースとライセンス情報は `PUBLIC-SUFFIX-LICENSE.md` に記載しています。

## ビルド

Windows 上で Python 3.10 以降を用意し、次を実行します。

```powershell
py -3 -m pip install pyinstaller
py -3 -m PyInstaller --noconfirm --clean --onefile --windowed --name ProtonPassDuplicateManager --add-data "outputs/public_suffix_list.dat;." --add-data "outputs/PUBLIC-SUFFIX-LICENSE.md;." --add-data "outputs/sample.csv;." outputs/app.py
```

`dist\ProtonPassDuplicateManager.exe` が生成されます。


