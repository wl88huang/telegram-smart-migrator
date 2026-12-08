# 第三方授權與發布

| 元件或資料 | 上游授權／條款 |
| --- | --- |
| Telethon | MIT。[專案](https://github.com/LonamiWebs/Telethon) |
| Qt for Python／PySide6 Essentials | LGPL-3.0／GPL-3.0／商業選項，以使用模組及上游發行版為準。[Qt 授權](https://www.qt.io/licensing/) |
| qasync | BSD 2-Clause。[專案](https://github.com/CabbageDevelopment/qasync) |
| GeoNamesCache／GeoNames 地名 | GeoNamesCache 為 MIT；GeoNames 資料適用 CC BY 4.0，資料歸屬 GeoNames。[套件](https://github.com/yaph/geonamescache) · [GeoNames 資料](https://www.geonames.org/export/) |
| Pillow | MIT-CMU 類型的 HPND 自由授權。[專案授權](https://github.com/python-pillow/Pillow/blob/main/LICENSE) |
| pypdf | BSD 3-Clause。[專案](https://github.com/py-pdf/pypdf) |
| defusedxml | Python Software Foundation 授權。[專案](https://github.com/tiran/defusedxml) |
| python-qrcode | BSD 3-Clause。[專案](https://github.com/lincolnloop/python-qrcode) |
| 選配 EasyOCR、PyTorch、TorchVision | EasyOCR 為 Apache-2.0，PyTorch 和 TorchVision 為 BSD 類型。模型來自 EasyOCR 設定指定的上游下載點。各模型權重如有獨立條款，請依該發行頁確認。[EasyOCR](https://github.com/JaidedAI/EasyOCR) · [PyTorch](https://github.com/pytorch/pytorch) · [TorchVision](https://github.com/pytorch/vision) |
| 選配 Sentence Transformers 與自備權重 | 套件為 Apache-2.0。模型權重依各模型卡及授權，例如自備相容的多語小型 Embedding 模型。工具與 ZIP 不散佈權重。[Sentence Transformers](https://github.com/huggingface/sentence-transformers) |
| Telegram | 服務使用遵循 [Telegram API 使用條款](https://core.telegram.org/api/terms)。 |
| 合成截圖字型 | 開發環境可能使用 Noto CJK。ZIP 不散佈字型本體。[Noto CJK](https://github.com/notofonts/noto-cjk) |

上表涵蓋直接依賴及選配模型入口。實際發布前，應以鎖定環境的套件清單與本文複查間接依賴和平台 wheel 隨附聲明。

**本專案採用 MIT License。** 第三方元件仍遵循各自的授權條款。
