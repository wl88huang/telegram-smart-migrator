# 從 V1.0 升級至 V1.1

1. 結束 V1.0。備妥最新 SQLite 備份，並把個人資料留在自己的本機或受限 NAS。程式資料預設在 `%LOCALAPPDATA%\TelegramTravelMigrator`。
2. 用 `Get-FileHash -Algorithm SHA256 檔名.zip` 核對 V1.1 ZIP，解壓到新的本機資料夾。執行 `update.bat` 或 `install.bat` 建立這份程式自己的 Python 3.12 venv。若在既有 Git clone 內更新，請確認 checkout 指向已取得的 V1.1 版本，再執行 `update.bat --git`。腳本只接受 fast-forward。
3. 需要 CUDA OCR 時，在 V1.1 資料夾執行 `install-ocr.bat cuda`，再用 `acceptance.bat cuda` 驗收。這些腳本僅安裝 Python 依賴，不修改系統驅動、WSL2 或其他應用環境。
4. 執行 `start.bat`。V1.1 沿用原本的 SQLite、Session 及帳號設定檔命名。SQLite 新增相容資料表，原複製 ID、Topic、分類及完成狀態仍在。使用有效 Session 時可留空手機號碼。
5. 在分類預覽可按「重新分類已掃描資料」，直接利用 V1.0 保存的文字及證據。初次使用新的歷史日期範圍時會走訪該範圍的歷史中繼資料。已保存的附件文字、OCR 與地理證據可沿用。若要補做缺失的 OCR、切換辨識模型或重建索引，按實際需要選擇重掃與重新辨識。
6. 先用獨立測試組合做 Dry Run、試轉傳及回讀，確認既有發送不重複，再依流程選正式來源。若專案 SQLite 被移至自訂位置，V1.0 彼此不共享該位置設定。請避免交替使用兩份不同時間點的搬移資料庫。
