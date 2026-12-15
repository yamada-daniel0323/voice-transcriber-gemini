# Gemini Voice to Text

音声ファイルを **Gemini で話者ごとに文字起こし** し、Google ドキュメントに書き出す Web アプリです（Python / Flask）。

## できること

- **話者分離つき文字起こし**：「話者・開始・終了・発言」の形で出力します。Gemini の構造化出力（JSON スキーマ）を使っているので、形式が崩れません
- **長い音声の自動分割**：ffmpeg で一定の秒数ごとに分けて順番に処理し、あとで1本につなげます。進み具合は画面で確認できます
- **DB に保存**：結果を PostgreSQL（SQLAlchemy）に保存し、一覧から選んで再利用できます
- **Google ドキュメントへの出力**：OAuth でログインし、テンプレートのドキュメントをコピーして書き込みます。保存先は指定した Drive フォルダです
- **出力形式**：JSON / CSV / SRT（字幕）/ Markdown

## 技術スタック

Python / Flask / Google Gemini API（google-genai）/ SQLAlchemy + PostgreSQL / Google Docs・Drive API（OAuth 2.0）/ ffmpeg

## セットアップ

```bash
pip install -r requirements.txt
cp .env.example .env    # GEMINI_API_KEY などを設定
python app.py           # http://127.0.0.1:5000
```

- 長い音声を分割するには ffmpeg が必要です
- Google ドキュメントに出力するには、Google Cloud で OAuth クライアントを作り、その JSON のパスを `GOOGLE_OAUTH_CLIENT_SECRET_PATH` に設定してください

## コマンドラインで使う

```bash
python main.py input.wav --format srt --out out.srt
```

## 構成

```
app.py       # Web アプリ（アップロード・分割・進捗・DB保存・Docs出力）
main.py      # Gemini 呼び出し（話者分離・JSON スキーマ）
gdocs.py     # Google Docs / Drive 連携（OAuth・テンプレートのコピー）
db.py        # DB モデル（文字起こし・出力履歴）
text.html    # 画面のテンプレート
scripts/     # 分割文字起こし・API の利用上限を確認するスクリプト
```
