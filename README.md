# Telegram Smart Migrator

免費、開源、隱私優先的 Telegram 智慧分類與搬移工具。

![Version](https://img.shields.io/badge/Version-V1.1.1-blue)
![License](https://img.shields.io/badge/License-MIT-green)
![Platform](https://img.shields.io/badge/Platform-Windows-blue)
![Tests](https://img.shields.io/badge/Tests-79%20Passed-brightgreen)
![GitHub Stars](https://img.shields.io/github/stars/wl88huang/telegram-smart-migrator)

[English](README.en.md) · [下載最新版本](https://github.com/wl88huang/telegram-smart-migrator/releases/latest) · [V1.1.1 升級指南](docs/UPGRADE-1.1.1.zh-TW.md) · [本機驗收](docs/ACCEPTANCE.zh-TW.md) · [測試報告](docs/TEST-REPORT.zh-TW.md)

## 📖 專案介紹

將散落在 Telegram 中的訊息、圖片、影片、連結及文件，整理成井然有序的 Topics 主題分類。

支援本機 OCR、多語言辨識、完整相簿搬移、重新分類、斷點續傳及資料完整性驗證，無須使用付費 AI API。

## 🎯 適合哪些使用情境？

| 使用情境 | 整理內容 |
|---|---|
| ✈️ 旅遊收藏 | 景點、美食、住宿、交通 |
| 📈 投資理財 | 股票資訊、財經新聞、投資筆記 |
| 🤖 AI 與開發工具 | GitHub 專案、AI 工具、技術文章 |
| 🍜 美食收藏 | 餐廳、食譜、待訪清單 |
| 🛍️ 購物收藏 | 商品資訊、優惠、比價 |
| 📚 知識管理 | 教學、書籍、研究資料 |
| 💼 工作資料 | 文件、工作筆記、參考資料 |

目前版本以旅遊智慧分類為主，其他情境可透過手動分類及重新分類功能整理。各情境專屬的自動分類範本將於未來版本逐步加入。

## ✨ 核心功能

- 🆓 完全免費，MIT 開源授權
- 🔒 本機資料處理，不需要付費 AI API
- 🌏 繁中、簡中、英文、日文、韓文 OCR
- 🚀 支援 NVIDIA CUDA 加速
- 📂 Telegram Topics 主題管理
- 🖼️ 保留完整相簿及附件
- 🔄 增量掃描與斷點續傳
- 🏷️ 已搬移訊息重新分類
- 🛡️ 防止重複搬移及資料完整性驗證
- 💾 SQLite 本機資料管理與備份

## 📊 實際測試成果

| 測試項目 | 結果 |
|---|---:|
| 實際搬移訊息 | 411 則 |
| 附件核對 | 336 則含附件訊息 |
| 自動化測試 | 79 / 79 通過 |
| Windows CI | ✅ 通過 |
| Ubuntu CI | ✅ 通過 |

## 🖥️ 操作介面


![分類預覽合成範例](docs/screenshots/synthetic-review.png)

## 安裝與啟動

1. 取得 Windows ZIP 及 SHA-256 檔並核對，解壓至可寫入的本機資料夾。
2. 執行 `install.bat`。需使用 Python 3.12 x64，腳本可透過 Windows `winget` 安裝。套件安裝和 Telegram 操作需要網路。
3. 執行 `start.bat`。程式的虛擬環境位於專案的 `.venv`，資料、登入 Session 及預設設定在 `%LOCALAPPDATA%\TelegramTravelMigrator`。
4. 選配 OCR 可在命令列執行 `install-ocr.bat`（CPU），或 `install-ocr.bat cuda`（RTX 4070 等相容 GPU，需事先安裝支援 CUDA 13.0 的驅動）。各語言模型按需取得，GUI 顯示載入／下載階段和實際裝置。依賴與模型留在本機。
5. 選配語意分類可在此工具的 venv 使用 `.venv\Scripts\python.exe -m pip install -r requirements-semantic.txt`，並在 GUI 指定本機多語 Embedding 模型資料夾。請用可信的 Sentence Transformers safetensors 模型，且模型組件僅含 Transformer、Pooling、Normalize。只補強旅遊資訊類型，地點仍由規則與可讀證據決定。啟用與否不影響基本版使用，工具不主動下載模型權重。

## 操作

1. 取得 [Telegram 應用程式 API ID 和 API Hash](https://my.telegram.org/apps)，在本機輸入。可用「手機驗證碼登入」或「QR Code 登入」。iPhone 在 Telegram 的「設定 → 裝置 → 連結桌面裝置」掃描電腦畫面。工具支援 Telegram 兩步驟驗證和有效 Session 沿用。若遇錯誤，可開啟本機登入診斷，查驗階段、非敏感錯誤類型和 DC。
2. 選自己的私人來源廣播頻道和獨立測試用的私人 Topics 群組。新增或修改群組後按「重新整理頻道和群組」。完整清單會標示未開啟 Topics 的群組。
3. 選開始／結束日，或不勾日期門檻以掃描全部 Telegram 可讀歷史。相同範圍再次掃描時預設只讀上次完成後的新 ID。「重新掃描指定範圍」和「重新辨識附件及 OCR」可分開選。掃描進度顯示本次讀取、新增、歷史累計、快取及重新辨識數。中斷時以已提交的 SQLite 游標接續。
4. 在分類預覽檢查國家、城市／區域、類型、信心、候選與原始 OCR。可按文字、附件名及狀態搜尋、批次指定、合併、重分類已掃描資料，以及查看圖片和相簿縮圖。可選國家、城市、資訊類型或混合模式，並為自動分類設定建立獨立話題所需的最少訊息數。手動指定可保留獨立話題。
5. 在備份頁選本機磁碟或 NAS 路徑。可匯出來源清單、SQLite 和附件。備份附件可另算 SHA-256，程式顯示速度、已完成件數、容量、用時與可用磁碟空間。容量未知時顯示「未知」。可接續帶有「未完成.txt」且有 V1.1 進度檔的備份，已驗證的附件會保留。管理儲存位置可調整 SQLite、模型、縮圖、暫存與輸出位置，資料庫維持本機。
6. 執行 Dry Run。工具會列出預計新增、重複略過、系統服務、限制與原因，以及新舊話題。獨立測試須實際複製並成功讀回驗證純文字、附件及相簿，正式複製才會對不同的正式來源與目的地解鎖。核對帳號、來源、目的地成員及配對後勾選確認。正式複製另有第二次確認。
7. 複製後在介面核對結果並查看 HTML、CSV、JSON。若有已送出待驗證項目，程式會先讀回核對。Telegram 已明確拒絕的項目可重試。對送出結果不明的項目，只有得到唯一可信的來源標頭及內容匹配才會更新成功紀錄。

## 重新分類已搬移訊息

登入並選取原來源、原目的地後，在「2 分類預覽」選擇「待分類」或「已複製」，可依目前話題、國家、城市、附件類型及文字、Hashtag、原始 OCR 搜尋。以 Ctrl 或 Shift 選取多筆後，按「重新分類已搬移訊息」。選到相簿任一成員即納入完整相簿。操作視窗可檢視原文、附件名、來源連結、目前話題與縮圖。

1. 按「重新整理話題」，用名稱搜尋並選擇既有話題。也可選「新增話題…」，建立會等到確認後才執行。
2. 執行 Dry Run。核對舊話題、各筆現有副本與目標話題，再勾選確認。工具以 Telegram 原生轉傳由原來源建立新副本，驗證新話題與內容後才切換本機主要副本。原有 411 筆之類的歷史成功數不會因切換而增加或下降。
3. 舊副本預設保留。若勾選「驗證成功後，詢問是否移除舊話題中的副本」，或日後從歷史選「核對／移除舊副本…」，程式會列出本次目的地、話題與新舊訊息 ID。需要目的地群組的管理員刪除權限並再次獨立確認。整次操作有未驗證資料時會保留舊副本。
4. 中斷後從歷史選「接續／重試」。已取得新 ID 的批次只需驗證。送出結果不明時先核對目的地，缺乏唯一可信對應時保持待核對，不重送。可放棄尚未送出的組別，已送出待核對的組別仍保留在紀錄中。
5. 「查看驗證結果」重新讀回本次主要副本並匯出 HTML、CSV、JSON。「唯讀核對／差異」會提示手動轉傳、刪除、改名或其他不一致，並列出可供人工確認的候選，不採用候選作為主要副本。

## 分類、資料及驗證範圍

- 分類整併別名、Hashtag、正文、相簿說明、附件檔名、備存預覽、OCR、EXIF、PDF 與部分 Word／Excel 文字。地點衝突時保留「待分類」。OCR 自動多語依 EasyOCR 相容的五組模型辨識，針對大型圖做分區，保存去重文字及快取。可從介面清除指定來源的 OCR 索引。
- Threads、Instagram、Facebook 和一般網站以 Telegram 已保存的預覽為限。選配地圖短網址解析只向允許的 Google Maps／NAVER Map 第一方主機請求 HTTPS 重新導向。無內容可取的連結保留原始網址及原因。
- 受保護內容以清單與限制狀態呈現。來源操作唯讀，搬移以目的地原生轉傳為限。原始日期、ID、連結與分類保存在 SQLite。重試或補件可能晚於原始順序，報告會列出可用欄位差異。
- 完整性欄位驗證核對兩端的文字、格式、連結、Topic、附件類型、檔名、可取得的大小、媒體識別碼與相簿關聯。備份附件的 SHA-256 與 Telegram 兩端欄位驗證是不同結果。
- 統計使用人工標註的合成資料來觀察規則表現。對真實旅遊歷史的覆蓋率須另行驗收，不應視為準確率保證。

## 開發與交付

- `acceptance.bat` 執行自動化測試及本機 GUI 啟動檢查。加 `cpu` 或 `cuda` 可用生成圖片試跑對應的 OCR 裝置。
- `build-zip.bat` 產生 Windows ZIP 與 SHA-256 到 `dist`。
- [BUG 與 UX 對照表](docs/BUGS-AND-UX.zh-TW.md) · [安全檢查](docs/SECURITY-REVIEW.zh-TW.md) · [第三方授權](docs/THIRD-PARTY.md) · [更新紀錄](CHANGELOG.md)。

## 開源授權

本專案採用 [MIT License](LICENSE)。第三方套件及模型遵循各自的授權條款。
