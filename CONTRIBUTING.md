# 貢獻指南

1. 使用 Python 3.12 的獨立 venv，安裝 `requirements.txt`。
2. 執行 `python -m unittest discover -s tests -v`。本機 GUI 啟動檢查為 `python -m travel_migrator --self-check`。
3. 以虛構 Telegram 資料、生成圖片及本機暫存資料庫建立測試。新增 Telegram RPC 時請在測試中確認登入、只讀查詢及目的地寫入的使用範圍。
4. PR 應說明變更、已實測環境、已知限制及資料安全影響。保持既有 PR 基準，提交前執行 `git diff --check` 並複查 staged 檔案。
5. 授權尚待所有者決定。請勿提交未獲授權的第三方程式碼、模型、旅遊備份或任何憑證。
