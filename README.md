# 無料ツールだけで作る 英語解説動画 自動生成システム

1920x1080 / 30fps の英語解説動画（3分前後）を、台本JSONから自動生成します。
追加課金なし：edge-tts（音声）、Pixabay API（無料キー）、NASA Image Library（キー不要）、FFmpeg、Pillow を使います。

## セットアップ（PowerShell）

```powershell
winget install Gyan.FFmpeg
```

```powershell
python -m pip install -r requirements.txt
```

```powershell
Copy-Item .env.example .env; notepad .env
```

`.env` の `PIXABAY_API_KEY=` に https://pixabay.com/api/docs/ で取得したキーを書きます（BOM付きUTF-8でも読めます）。
キーがなくても動作し、その場合 Pixabay のシーンは NASA 画像 → グラデーション背景 の順に代替されます。

任意：`assets/bgm.mp3` を置くと、音量12%でループミックスされます（最後の3秒でフェードアウト）。

## 使い方

```powershell
python generate_video.py
```

`input/*.json` をすべて処理 → `output/{video_id}.mp4` と `output/{video_id}_meta.txt` を出力し、JSONを `processed/` へ移動します。

```powershell
python watch_folder.py
```

`input/` を5秒ごとに監視し、新しいJSONを古い順に1本ずつ処理します。失敗したJSONは `input/xxx.json.error` に改名され、ログは `output/logs/` に残ります（`.json` に戻せば再処理）。

オプション：`--voice en-US-ChristopherNeural` / `--rate +5%` / `--preset faster`（x264速度）/ `--keep-temp`（`assets/work/` を残してデバッグ）

## 台本JSON

`samples/space_mystery_001.json` を参照してください。シーンごとに `source`（`nasa` / `pixabay`）、`query`、`highlight_text`、`narration` を指定します。
任意でトップレベルに `"voice"`、`"rate"` を書くと、その動画だけ設定を上書きできます。
冒頭ではタイトルを読み上げます。読み上げる文を変えたいときは `"intro_text": "..."`、読み上げをやめたいときは `"intro_narration": false` を指定します。
3分の動画にするには、ナレーション合計で約420〜450語（1シーン2〜3文 × 15〜20シーン）が目安です。

## 処理の流れ（音ズレ対策）

1. シーンごとに edge-tts でMP3を生成し、文単位のタイミング（SentenceBoundary）も取得
2. 素材取得：指定ソース → 単語1つに減らして再検索 → もう一方のソース → FFmpeg生成のダークグラデーション（エラーでは止まりません）
3. Pillow で字幕・強調テロップ・タイトルカードの透過PNGを生成（ImageMagick / TextClip 不使用）
4. シーンごとに、**音声の長さ（＋前後の余白）ぴったりのフレーム数**でクリップを作成。静止画は `zoompan` でケンバーンズ効果、強調テロップはフェードイン/アウト、字幕は文のタイミングで切り替え
5. タイトル演出クリップを先頭に追加（タイトルを読み上げ、最低3秒）
6. 全クリップを無劣化で連結（音声はPCMのまま連結してから最後にAAC化するので、シーン数が多くてもズレが溜まりません）＋BGMミックス
7. 音量を2パスの loudnorm で -14 LUFS / -1.5 dBTP にそろえる（YouTube の基準。小さい音は上げてもらえないため）

補足：
- edge-tts の音声の前後にある無音（約0.25秒＋0.35秒）は削っているので、シーン間の無音は約0.6秒です。
- NASA画像は、1920x1080 にするのに1.25倍より大きく引き伸ばす必要があるもの・縦長のもの・地図／グラフ／ロゴ／会見写真などを除外します。除外した画像は `media_cache.json` の `rejected` に記録し、二度とダウンロードしません。

FFmpeg には相対パスだけを渡します（スクリプトが自身のフォルダへ `chdir` します）。
`assets/media_cache.json` がダウンロード済み素材と使用履歴を管理し、同じ動画内での素材の重複を防ぎ、ほかの動画でも未使用の素材を優先します。

## 注意

- メタデータの概要欄にはクレジット（Pixabay の投稿者名とURL / NASA の画像ID）を自動で追記しています。NASA画像は原則パブリックドメインですが、NASAのロゴや人物が写っている素材には利用ガイドラインがあります。
- edge-tts は Microsoft Edge の読み上げサービスを使う非公式ライブラリです。仕様が変わると動かなくなる可能性があります。
