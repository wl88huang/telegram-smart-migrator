# Telegram API 與開源專案研究

開發基準為 Telethon 1.46.0。Telegram 文件同時可能索引到舊的 `channels.createForumTopic` 和目前的 `messages.createForumTopic`。此版本的 Telethon TL 類別使用 `functions.messages` 的 CreateForumTopic、GetForumTopics 和 GetForumTopicsByID。自動化測試會建構並序列化原始 TL 請求，防止誤用舊命名空間。[Telegram 建立 Topic](https://core.telegram.org/method/messages.createForumTopic) · [Telegram Topics](https://core.telegram.org/api/forum)

- **歷史與來源唯讀**。帳號登入後，Telethon 的 `get_dialogs` 列出可用對話，`iter_messages` 以 ID 界線和快照上界走訪歷史。先從最新 ID 往回讀取並存 SQLite，送出時再以來源 ID 遞增順序處理。程式在 Telegram 上僅用讀取、目的地 Topic 建立與原生轉傳請求。[Telethon Client 文件](https://docs.telethon.dev/en/stable/modules/client.html)
- **原生轉傳**。`messages.forwardMessages` 接受 `from_peer`、來源 ID 陣列、`to_peer`、一對一對應的 `random_id` 陣列，以及目的地 `top_msg_id`。程式保留轉傳標頭和相簿說明的 API 預設，透過 `UpdateMessageID` 對應伺服器訊息 ID。相簿成員同批送出，再讀回驗證群組。保護限制會記錄為失敗或受限制，沒有重新上傳路徑。Telegram 伺服器拒絕付費轉傳時，程式也不會授權扣款。[原生轉傳](https://core.telegram.org/method/messages.forwardMessages) · [UpdateMessageID](https://core.telegram.org/constructor/updateMessageID) · [Telegram API 條款](https://core.telegram.org/api/terms)
- **持久化與未知結果**。Telegram 文件說明 `random_id` 用於防止重複送出，未提供可依賴的永久去重期限。程式於送出前在 SQLite 保存 ID、分類、來源指紋和目的地可見範圍，接到結果再提交映射。若回應遺失，最多查最近 500 則目的地訊息，核對來源轉傳標頭、內容及 Topic。原始訊息本身已是從其他頻道轉傳時，Telegram 可能只保留前一層的來源，結果會留給人工核對。只有已明確拒絕的送出才能重新提交。[轉傳參數及可回傳錯誤](https://core.telegram.org/method/messages.forwardMessages)
- **tgmirror** 使用 Pyrogram 運行啟動回補、即時轉傳與保留狀態，並另有下載後重新上傳模式。這個工具採用狀態回補和原生轉傳設計；受保護內容的處理依 Telegram 回傳限制記錄。[CrCs2O4/tgmirror](https://github.com/CrCs2O4/tgmirror)
- **Telegram History Exporter** 使用 Telethon 匯出文字、媒體中繼資料和 JSON，包含本機最後訊息 ID 與 FloodWait 管理。此專案採 SQLite 保存來源資料及目的地映射，將匯出和實際轉傳分成兩個操作。[MehediMK/telegram_history_exporter](https://github.com/MehediMK/telegram_history_exporter)
- **本機技術**。桌面介面使用 PySide6 Essentials 和 qasync；地名候選以 GeoNamesCache 和多語別名規則處理；EasyOCR 模型為選配。Pillow 處理影像和 EXIF，pypdf 擷取 PDF 文字，defusedxml 讀取 OOXML 中的文字節點。[GeoNamesCache](https://github.com/yaph/geonamescache) · [EasyOCR](https://github.com/JaidedAI/EasyOCR) · [Qt 6.8 支援平台](https://doc.qt.io/qt-6.8/supported-platforms.html)

## V1.1 登入補充

Telethon 1.46.0 的原始 RPC 迴圈在 request_retries=0 時仍會執行一次。伺服器回覆遷移時，函式可能先完成資料中心重連，迴圈耗盡後仍拋出原本的遷移錯誤。V1.1 只對登入遷移增加有限次重送，Telethon 已切換到目標時沿用該連線。既有搬移請求維持原有規則。[Telethon 說明](https://docs.telethon.dev/en/stable/modules/client.html)

QR 登入使用 Telegram 官方 ExportLoginToken、UpdateLoginToken 與 ImportLoginToken 流程。出示 QR 前註冊更新事件，到期最多自動換碼一次。成功、取消或失敗皆關閉臨時登入更新。[Telegram QR login](https://core.telegram.org/api/qr-login)

## V1.1.1 跨話題重新分類

Telegram 的 `messages.editMessage` 結構支援編輯文字、媒體、格式及部分排程，沒有可修改已存在訊息 Topic 的參數。Topics 文件的話題編輯管理的是話題屬性。因此採原生 `messages.forwardMessages` 搭配目的話題，讀回新副本後切換主要對應。一般話題（General）的轉傳使用 API 預設路由。原生轉傳可帶入原始轉傳標頭與附件，並保留禁止轉傳限制。[Telegram Topics](https://core.telegram.org/api/forum) · [messages.editMessage](https://core.telegram.org/method/messages.editMessage) · [messages.forwardMessages](https://core.telegram.org/method/messages.forwardMessages)

移除副本僅透過 `channels.deleteMessages`，請求包含已核對的目的地超級群組 `InputChannel` 及確切訊息 ID。此 API 沒有「只有另一副本仍存在才移除」等條件參數。工具在送出前重新驗證訊息、相簿、權限與話題。真實 Telegram 帳號的跨話題操作與相簿移除行為仍待獨立測試群組驗收。[channels.deleteMessages](https://core.telegram.org/method/channels.deleteMessages) · [messages.getForumTopics](https://core.telegram.org/method/messages.getForumTopics)
