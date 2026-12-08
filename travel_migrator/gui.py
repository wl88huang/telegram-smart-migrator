import asyncio
import io
import json
import math
import re
import time
from collections import Counter
from datetime import UTC, datetime, timedelta
from pathlib import Path

from PySide6.QtCore import QAbstractTableModel, QDate, QModelIndex, Qt, QUrl
from PySide6.QtGui import QDesktopServices, QPixmap
from PySide6.QtWidgets import (
    QAbstractItemView,
    QCheckBox,
    QComboBox,
    QDateEdit,
    QDialog,
    QDialogButtonBox,
    QFileDialog,
    QFormLayout,
    QGridLayout,
    QGroupBox,
    QHBoxLayout,
    QHeaderView,
    QInputDialog,
    QLabel,
    QLineEdit,
    QMainWindow,
    QMessageBox,
    QPlainTextEdit,
    QProgressBar,
    QPushButton,
    QScrollArea,
    QSpinBox,
    QSplitter,
    QTableView,
    QTabWidget,
    QVBoxLayout,
    QWidget,
)

from . import VERSION
from .classify import Classifier, normal
from .engine import Cancelled, Control, Engine, new_output
from .extract import OCR
from .login import Login, LoginDiagnostics, LoginIssue, problem
from .model import DRY, LIVE, PENDING, TAIPEI, TEST, Flood, local_date
from .report import LABELS, primary_category, write_dry_run, write_report
from .storage import Locations, atomic_json
from .telegram import Telegram

EMPTY_INDEX = QModelIndex()
HEADERS = ("來源 ID", "原始日期（台北）", "文字／附件", "主題", "國家", "城市", "類型", "信心", "搬移狀態")


class MessagesTable(QAbstractTableModel):
    def __init__(self):
        super().__init__()
        self.rows = []

    def replace(self, rows):
        self.beginResetModel()
        self.rows = rows
        self.endResetModel()

    def rowCount(self, parent=EMPTY_INDEX):
        return 0 if parent.isValid() else len(self.rows)

    def columnCount(self, parent=EMPTY_INDEX):
        return 0 if parent.isValid() else len(HEADERS)

    def headerData(self, section, orientation, role=Qt.ItemDataRole.DisplayRole):
        if orientation == Qt.Orientation.Horizontal and role == Qt.ItemDataRole.DisplayRole:
            return HEADERS[section]
        return None

    def data(self, index, role=Qt.ItemDataRole.DisplayRole):
        if not index.isValid() or role != Qt.ItemDataRole.DisplayRole:
            return None
        msg, label, row = self.rows[index.row()]
        snippet = msg.text.splitlines()[0][:250] if msg.text else msg.media.get("name") or msg.media.get("kind")
        return (
            str(msg.id), local_date(msg.date), snippet or "", primary_category(label, row), label.country, label.city or label.region,
            label.kind, f"{label.score:.0%}", "系統服務" if msg.service else LABELS[row["status"]],
        )[index.column()]


class Window(QMainWindow):
    def __init__(self, store, root, locations=None):
        super().__init__()
        self.store, self.root = store, root
        self.locations = locations or Locations(root)
        self.restart_required = False
        self.api = self.engine = self.control = self.task = None
        self.rows = []
        self.dialogs = []
        self.controls = []
        self.qr_dialog = self.active_dialog = None
        self.setWindowTitle(f"Telegram Travel Migrator V{VERSION}")
        self.resize(1230, 850)
        self.setMinimumSize(860, 640)
        self.tabs = QTabWidget()
        self.build_setup()
        self.build_review()
        self.build_transfer()

        bottom = QHBoxLayout()
        self.progress = QProgressBar()
        self.progress.setRange(0, 100)
        self.status = QLabel("請登入 Telegram，選擇私人來源頻道。")
        self.status.setWordWrap(True)
        self.pause_button = self.button("暫停", self.pause, tracked=False)
        self.stop_button = self.button("取消目前作業", self.cancel, tracked=False)
        bottom.addWidget(self.status, 3)
        bottom.addWidget(self.progress, 2)
        bottom.addWidget(self.pause_button)
        bottom.addWidget(self.stop_button)

        outer = QVBoxLayout()
        outer.addWidget(self.tabs, 1)
        outer.addLayout(bottom)
        widget = QWidget()
        widget.setLayout(outer)
        self.setCentralWidget(widget)
        self.toggle(False)

    def button(self, text, action, tracked=True):
        button = QPushButton(text)
        button.clicked.connect(action)
        if tracked:
            self.controls.append(button)
        return button

    def field(self, text="", secret=False):
        widget = QLineEdit()
        widget.setPlaceholderText(text)
        if secret:
            widget.setEchoMode(QLineEdit.EchoMode.Password)
        return widget

    def build_setup(self):
        page = QWidget()
        layout = QVBoxLayout(page)
        account = QGroupBox("Telegram 使用者帳號")
        form = QFormLayout(account)
        self.api_id = self.field("Telegram 應用程式的數字 ID")
        self.api_hash = self.field("僅用於目前執行階段", secret=True)
        self.phone = self.field("例 +886…，已有有效 Session 時可留空")
        self.profile = self.field("default")
        form.addRow("API ID", self.api_id)
        form.addRow("API Hash", self.api_hash)
        form.addRow("手機號碼", self.phone)
        form.addRow("本機登入設定檔", self.profile)
        login_buttons = QHBoxLayout()
        login_buttons.addWidget(self.button("手機驗證碼登入", lambda: self.start(self.login, "phone")))
        login_buttons.addWidget(self.button("QR Code 登入", lambda: self.start(self.login, "qr")))
        login_buttons.addWidget(self.button("開啟登入診斷", self.open_login_report))
        form.addRow(login_buttons)
        self.account_status = QLabel("尚未登入")
        form.addRow(self.account_status)
        layout.addWidget(account)

        chats = QGroupBox("選擇搬移來源與目的地")
        form = QFormLayout(chats)
        self.source = QComboBox()
        self.target = QComboBox()
        self.controls.extend([self.source, self.target, self.api_id, self.api_hash, self.phone, self.profile])
        self.source.currentIndexChanged.connect(self.refresh_preview)
        self.target.currentIndexChanged.connect(self.refresh_preview)
        form.addRow("來源私人廣播頻道", self.source)
        form.addRow("目的地私人 Topics 群組", self.target)
        self.listed = QLabel("登入後可查看此帳號可存取的頻道及群組。")
        self.listed.setWordWrap(True)
        chat_actions = QHBoxLayout()
        chat_actions.addWidget(self.button("重新整理頻道和群組", lambda: self.start(self.reload_dialogs)))
        chat_actions.addWidget(self.button("查看完整清單", self.show_dialogs))
        form.addRow(chat_actions)
        form.addRow(self.listed)
        layout.addWidget(chats)

        scan = QGroupBox("歷史掃描與本機辨識")
        form = QFormLayout(scan)
        self.full = QCheckBox("重新掃描指定範圍")
        self.recognize = QCheckBox("重新辨識附件及 OCR")
        self.start_enabled = QCheckBox("開始")
        self.end_enabled = QCheckBox("結束")
        self.scan_start = QDateEdit(QDate(2024, 3, 1))
        self.scan_end = QDateEdit(QDate.currentDate())
        dates = QHBoxLayout()
        for check, widget in ((self.start_enabled, self.scan_start), (self.end_enabled, self.scan_end)):
            widget.setCalendarPopup(True)
            widget.setDisplayFormat("yyyy-MM-dd")
            dates.addWidget(check)
            dates.addWidget(widget)
        self.scan_history_status = QLabel("尚未掃描此日期範圍")
        self.scan_history_status.setWordWrap(True)
        self.controls.extend([self.recognize, self.start_enabled, self.end_enabled, self.scan_start, self.scan_end])
        self.source.currentIndexChanged.connect(self.load_dates)
        for widget in (self.start_enabled, self.end_enabled):
            widget.toggled.connect(self.scan_status)
        for widget in (self.scan_start, self.scan_end):
            widget.dateChanged.connect(self.scan_status)
        self.media = QCheckBox("下載可解析附件到記憶體，讀取 PDF、Office 和圖片 EXIF")
        self.short = QCheckBox("向 Google Maps／NAVER Map 請求第一方短網址重新導向")
        self.ocr = QComboBox()
        self.ocr.addItems(["關閉", "自動多語", "繁體中文", "簡體中文", "日文", "韓文", "英文"])
        self.ocr.setCurrentText(self.store.setting("ocr-language") or "關閉")
        self.device = QComboBox()
        self.device.addItems(["CPU", "CUDA"])
        self.device.setCurrentText(self.store.setting("ocr-device") or "CPU")
        self.media.setChecked(self.store.setting("scan-media") == "1")
        self.short.setChecked(self.store.setting("scan-short") == "1")
        self.controls.extend([self.full, self.media, self.short, self.ocr, self.device])
        form.addRow("日期範圍（台北，未勾選即不限）", dates)
        form.addRow(self.scan_history_status)
        form.addRow(self.full)
        form.addRow(self.recognize)
        form.addRow(self.media)
        form.addRow(self.short)
        form.addRow("選配 OCR 語言（各語言搭配英文）", self.ocr)
        form.addRow("OCR 處理裝置", self.device)
        self.semantic_path = self.field("選配，本機 Embedding 模型資料夾")
        self.semantic_path.setText(self.store.setting("semantic-model"))
        self.controls.append(self.semantic_path)
        form.addRow("本機語意分類模型", self.semantic_path)
        scan_actions = QHBoxLayout()
        scan_actions.addWidget(self.button("掃描歷史資料", lambda: self.start(self.scan)))
        scan_actions.addWidget(self.button("清除本來源 OCR 索引", lambda: self.start(self.clear_ocr)))
        form.addRow(scan_actions)
        layout.addWidget(scan)
        layout.addStretch()
        scroll = QScrollArea()
        scroll.setWidgetResizable(True)
        scroll.setWidget(page)
        self.tabs.addTab(scroll, "1 帳號與掃描")

    def build_review(self):
        page = QWidget()
        layout = QVBoxLayout(page)
        filter_bar = QHBoxLayout()
        self.search = self.field("搜尋來源 ID、文字、連結、分類、地點或附件")
        self.search.textChanged.connect(self.filter_preview)
        self.state_filter = QComboBox()
        self.state_filter.addItems(["所有狀態", "失敗／受限制", "已複製", "尚未處理", "已複製待驗證", "待確認送出", "待分類"])
        self.state_filter.currentIndexChanged.connect(self.filter_preview)
        self.confidence = QSpinBox()
        self.confidence.setRange(0, 100)
        self.confidence.setSuffix("%")
        self.confidence.valueChanged.connect(self.filter_preview)
        filter_bar.addWidget(self.search, 2)
        filter_bar.addWidget(self.state_filter)
        filter_bar.addWidget(QLabel("最低信心"))
        filter_bar.addWidget(self.confidence)
        layout.addLayout(filter_bar)
        topic_filters = QHBoxLayout()
        self.facets = {}
        for key, name in (("topic", "目前話題"), ("country", "國家"), ("city", "城市"), ("media", "附件類型")):
            combo = QComboBox()
            combo.currentIndexChanged.connect(self.filter_preview)
            self.facets[key] = combo
            topic_filters.addWidget(QLabel(name))
            topic_filters.addWidget(combo, 1)
        layout.addLayout(topic_filters)
        actions = QHBoxLayout()
        actions.addWidget(self.button("指定選取訊息的主題", self.assign))
        actions.addWidget(self.button("新增／修改分類規則", self.edit_rule))
        actions.addWidget(self.button("合併分類", self.merge))
        actions.addWidget(self.button("分類統計", lambda: self.show_summary("分類統計", self.category_counts())))
        actions.addWidget(self.button("圖片／相簿預覽", lambda: self.start(self.preview_album)))
        actions.addWidget(self.button("重新分類已搬移訊息", lambda: self.start(self.reclass_dialog)))
        actions.addStretch()
        self.count = QLabel("0 則")
        actions.addWidget(self.count)
        layout.addLayout(actions)
        preferences = QHBoxLayout()
        self.topic_mode = QComboBox()
        for title, mode in (("國家＋城市＋資訊類型", "geo-kind"), ("國家優先", "country"),
                            ("城市優先", "city"), ("資訊類型優先", "kind"),
                            ("國家＋城市", "geo"), ("使用者自訂規則", "custom")):
            self.topic_mode.addItem(title, mode)
        self.topic_min = QSpinBox()
        self.topic_min.setRange(1, 1000)
        self.controls.extend([self.topic_mode, self.topic_min])
        self.topic_mode.currentIndexChanged.connect(self.save_topic_options)
        self.topic_min.valueChanged.connect(self.save_topic_options)
        self.source.currentIndexChanged.connect(self.load_topic_options)
        self.target.currentIndexChanged.connect(self.load_topic_options)
        preferences.addWidget(QLabel("主題模式"))
        preferences.addWidget(self.topic_mode, 1)
        preferences.addWidget(QLabel("建立獨立話題的最少訊息"))
        preferences.addWidget(self.topic_min)
        preferences.addWidget(self.button("重新分類已掃描資料", lambda: self.start(self.reclassify_cached)))
        layout.addLayout(preferences)

        self.model = MessagesTable()
        self.table = QTableView()
        self.table.setModel(self.model)
        self.table.setSelectionBehavior(QAbstractItemView.SelectionBehavior.SelectRows)
        self.table.setSelectionMode(QAbstractItemView.SelectionMode.ExtendedSelection)
        self.table.setAlternatingRowColors(True)
        self.table.horizontalHeader().setSectionResizeMode(QHeaderView.ResizeMode.Interactive)
        for section, pixels in enumerate((72, 186, 230, 192, 70, 105, 100, 60, 125)):
            self.table.setColumnWidth(section, pixels)
        self.table.selectionModel().selectionChanged.connect(self.show_details)
        self.details = QPlainTextEdit()
        self.details.setReadOnly(True)
        self.details.setPlaceholderText("選取訊息後可檢視原文、連結、附件、規則依據及驗證細節。")
        split = QSplitter(Qt.Orientation.Vertical)
        split.addWidget(self.table)
        split.addWidget(self.details)
        split.setSizes([470, 190])
        layout.addWidget(split, 1)
        self.tabs.addTab(page, "2 分類預覽")

    def build_transfer(self):
        page = QWidget()
        layout = QVBoxLayout(page)
        backup = QGroupBox("備份與驗證輸出")
        form = QFormLayout(backup)
        self.output = self.field(r"本機路徑、NAS 共用資料夾或已對應磁碟機")
        self.output.setText(self.store.setting("output") or str(self.locations.path("backup")))
        self.controls.append(self.output)
        output_row = QHBoxLayout()
        output_row.addWidget(self.output)
        output_row.addWidget(self.button("瀏覽", self.browse))
        form.addRow("備份資料夾", output_row)
        self.report_output = self.field("本機或 NAS 絕對路徑")
        self.report_output.setText(self.store.setting("report-output") or str(self.locations.path("reports")))
        self.controls.append(self.report_output)
        form.addRow("驗證報告路徑", self.report_output)
        form.addRow(self.button("管理本機儲存位置", lambda: self.start(self.relocate)))
        self.archive = QCheckBox("備份可下載的原始附件")
        self.controls.append(self.archive)
        self.hash_files = QCheckBox("另算附件 SHA-256，供備份檔案驗證")
        self.hash_files.setChecked(True)
        self.controls.append(self.hash_files)
        form.addRow(self.archive)
        form.addRow(self.hash_files)
        actions = QHBoxLayout()
        actions.addWidget(self.button("匯出來源清單及 SQLite 備份", lambda: self.start(self.backup)))
        actions.addWidget(self.button("接續未完成的附件備份", lambda: self.start(self.backup, True)))
        form.addRow(actions)
        layout.addWidget(backup)

        migration = QGroupBox("Telegram 複製與完整性驗證")
        form = QFormLayout(migration)
        self.gate = QLabel("尚未解鎖。正式複製前需完成獨立測試及驗證。")
        self.gate.setWordWrap(True)
        form.addRow(self.gate)
        self.dry_button = self.button("Dry Run（預設，僅模擬）", lambda: self.start(self.migrate, DRY))
        form.addRow(self.dry_button)
        form.addRow(self.button("測試複製並驗證", lambda: self.start(self.migrate, TEST)))
        self.live_button = self.button("正式複製並驗證", lambda: self.start(self.migrate, LIVE))
        form.addRow(self.live_button)
        self.retry_button = self.button("重新執行失敗項目／核對待確認", lambda: self.start(self.retry))
        form.addRow(self.retry_button)
        form.addRow(self.button("重新驗證並匯出 HTML／CSV／JSON", lambda: self.start(self.verify)))
        layout.addWidget(migration)
        self.transcript = QPlainTextEdit()
        self.transcript.setReadOnly(True)
        self.transcript.setMaximumBlockCount(100)
        layout.addWidget(self.transcript, 1)
        self.tabs.addTab(page, "3 備份、搬移與報告")

    def toggle(self, busy):
        for widget in self.controls:
            widget.setEnabled(not busy and not self.restart_required)
        self.pause_button.setEnabled(busy)
        self.stop_button.setEnabled(busy)
        if not busy and not self.restart_required:
            self.refresh_gate()

    def set_status(self, percent, status):
        if percent is not None:
            self.progress.setValue(percent)
        self.status.setText(status)

    def append(self, text):
        self.transcript.appendPlainText(text)

    def start(self, action, *args):
        if self.restart_required or self.task and not self.task.done():
            return
        self.control = Control(self.set_status)
        self.progress.setValue(0)
        self.toggle(True)
        if action == self.login:
            self.pause_button.setEnabled(False)
        self.task = asyncio.create_task(self.run(action, args))

    async def run(self, action, args):
        try:
            await action(*args)
        except Cancelled:
            self.set_status(None, "已取消。可以使用已保存的狀態繼續。")
        except Flood as exc:
            account = self.api.account if self.api and self.api.account else 0
            self.store.flood(account, exc.seconds)
            self.set_status(None, f"Telegram 要求等待 {exc.seconds} 秒才能重試。")
        except ValueError as exc:
            self.set_status(None, str(exc))
            self.append(str(exc))
            self.warn(str(exc))
        except Exception as exc:
            text = f"作業失敗（{type(exc).__name__}）。請查看報告或網路、權限及本機安裝。"
            self.set_status(None, text)
            self.append(text)
            self.warn(text)
        finally:
            self.pause_button.setText("暫停")
            self.task = None
            self.refresh_preview()
            self.toggle(False)

    def warn(self, text):
        dialog = QMessageBox(QMessageBox.Icon.Warning, "無法完成", text, parent=self)
        dialog.setAttribute(Qt.WidgetAttribute.WA_DeleteOnClose)
        dialog.open()

    async def wait_dialog(self, dialog):
        future = asyncio.get_running_loop().create_future()
        dialog.finished.connect(lambda result: future.set_result(result) if not future.done() else None)
        previous = self.active_dialog
        self.active_dialog = dialog
        dialog.open()
        try:
            if await future != QDialog.DialogCode.Accepted:
                raise Cancelled()
        finally:
            self.active_dialog = previous

    async def ask(self, title, label, secret=False, choices=None, parent=None):
        dialog = QInputDialog(parent or self)
        dialog.setWindowTitle(title)
        dialog.setLabelText(label)
        if secret:
            dialog.setTextEchoMode(QLineEdit.EchoMode.Password)
        if choices:
            dialog.setComboBoxItems(list(choices))
            dialog.setComboBoxEditable(False)
        try:
            await self.wait_dialog(dialog)
            return dialog.textValue()
        finally:
            dialog.deleteLater()

    async def pick_folder(self, title, start):
        dialog = QFileDialog(self, title, start)
        dialog.setFileMode(QFileDialog.FileMode.Directory)
        dialog.setOption(QFileDialog.Option.ShowDirsOnly)
        try:
            await self.wait_dialog(dialog)
            return dialog.selectedFiles()[0]
        finally:
            dialog.deleteLater()

    def pause(self):
        self.control.paused = not self.control.paused
        self.pause_button.setText("繼續" if self.control.paused else "暫停")
        self.status.setText("準備在目前的安全檢查點暫停。" if self.control.paused else "繼續執行。")

    def cancel(self):
        self.control.cancelled = True
        self.status.setText("已要求取消，等待目前的 Telegram 請求或本機步驟完成。")
        if self.active_dialog:
            self.active_dialog.reject()
        if self.qr_dialog:
            self.qr_dialog.reject()

    def open_login_report(self):
        path = LoginDiagnostics(self.root, "phone").path
        if path.is_file():
            QDesktopServices.openUrl(QUrl.fromLocalFile(str(path)))
        else:
            self.warn("尚無登入診斷。")

    def show_qr(self, url, seconds):
        import qrcode
        self.close_qr()
        qr = qrcode.QRCode(box_size=7, border=4)
        qr.add_data(url)
        qr.make(fit=True)
        stream = io.BytesIO()
        qr.make_image().save(stream, format="PNG")
        image = QPixmap()
        image.loadFromData(stream.getvalue())
        # Keep the modules crisp for the iPhone scanner.
        image = image.scaledToWidth(min(410, image.width()), Qt.TransformationMode.FastTransformation)
        self.qr_dialog = dialog = QDialog(self)
        dialog.setWindowTitle("Telegram QR Code 登入")
        dialog.setModal(True)
        layout = QVBoxLayout(dialog)
        label = QLabel("在 iPhone 的 Telegram 開啟「設定 → 裝置 → 連結桌面裝置」，掃描下方 QR Code。")
        label.setWordWrap(True)
        layout.addWidget(label)
        picture = QLabel(alignment=Qt.AlignmentFlag.AlignHCenter)
        picture.setPixmap(image)
        layout.addWidget(picture)
        layout.addWidget(QLabel(f"本張 QR Code 約 {seconds} 秒內有效。請確認是你正在操作的裝置。"))
        buttons = QDialogButtonBox(QDialogButtonBox.StandardButton.Cancel)
        buttons.rejected.connect(dialog.reject)
        dialog.rejected.connect(lambda: setattr(self.control, "cancelled", True))
        layout.addWidget(buttons)
        dialog.open()

    def close_qr(self):
        if self.qr_dialog:
            saved = self.qr_dialog
            self.qr_dialog = None
            saved.hide()
            saved.deleteLater()

    async def login(self, method):
        report = LoginDiagnostics(self.root, method)
        outcome = "CANCELLED"
        new_api = None
        try:
            delay = math.ceil(self.store.wait_until(0) - time.time())
            if delay > 0:
                report.record("登入限流", "仍在等待", 等待秒數=delay)
                raise LoginIssue("FLOOD_WAIT", f"目前仍在登入等待期，請在 {delay} 秒後手動重試。")
            id_text = self.api_id.text().strip()
            api_hash = self.api_hash.text().strip()
            profile = self.profile.text().strip() or "default"
            if not re.fullmatch(r"[1-9][0-9]{0,9}", id_text) or int(id_text) > 2**31 - 1:
                raise LoginIssue("API_ID_FORMAT", "請輸入有效的 Telegram API ID。")
            if not re.fullmatch(r"[a-fA-F0-9]{32}", api_hash):
                raise LoginIssue("API_HASH_FORMAT", "請輸入 32 位十六進位字元的 Telegram API Hash。")
            if not re.fullmatch(r"[a-zA-Z0-9_-]{1,32}", profile):
                raise LoginIssue("PROFILE_FORMAT", "本機設定檔名稱限 1～32 個英數字、底線或減號。")
            phone = self.phone.text().strip()
            self.api_hash.clear()
            self.phone.clear()
            if self.api:
                await self.api.client.disconnect()
            self.api = self.engine = None
            self.source.clear()
            self.target.clear()
            self.dialogs = []
            self.account_status.setText("正在登入")
            stem = self.root / f"profile-{profile}-{id_text}"
            report.data["原有 Session"] = stem.with_suffix(".session").is_file()
            report.record("開啟 Session", "開始")
            new_api = Telegram(stem, int(id_text), api_hash)
            auth = Login(new_api, self.store, self.control, report)
            user = await auth.authorize(
                method, phone,
                lambda: self.ask("Telegram 驗證碼", "請輸入最新驗證碼。若不符可重新輸入。", secret=True),
                lambda: self.ask("Telegram 兩步驟驗證", "請輸入兩步驟驗證密碼。若不符可重新輸入。", secret=True),
                self.show_qr, self.close_qr,
            )
            if not user or user.bot:
                raise LoginIssue("ACCOUNT_TYPE", "請登入 Telegram 使用者帳號。")
            new_api.account = user.id
            await self.control.cooldown(self.store, user.id)
            classifier = await asyncio.to_thread(Classifier)
            self.api = new_api
            self.engine = Engine(new_api, self.store, classifier)
            self.account_status.setText(f"已登入使用者 ID {user.id}")
            report.record("載入對話", "開始")
            await self.reload_dialogs()
            outcome = "OK"
        except Cancelled:
            raise
        except Exception as exc:
            issue = problem(exc)
            if isinstance(exc, Flood):
                self.store.flood(0, max(1, exc.seconds))
                issue = LoginIssue("FLOOD_WAIT", f"Telegram 要求等待 {exc.seconds} 秒再試。")
            outcome = issue.code
            report.data["失敗階段"] = report.stage
            if exc.__class__.__module__.startswith("telethon.errors."):
                report.data["Telegram 錯誤類型"] = exc.__class__.__name__
            if new_api and self.api is not new_api:
                await new_api.client.disconnect()
                self.account_status.setText("尚未登入")
            raise issue from None
        finally:
            self.close_qr()
            if outcome == "CANCELLED" and new_api and self.api is not new_api:
                await new_api.client.disconnect()
            try:
                report.finish(outcome)
            except OSError:
                self.append("登入診斷無法寫入本機資料夾。")

    async def reload_dialogs(self):
        if not self.engine or not self.api:
            raise ValueError("請先登入 Telegram。")
        selected = (self.source.currentData(), self.target.currentData())
        self.dialogs = await self.engine.read(self.control, self.api.dialogs)
        for combo, peers, label, old in (
            (self.source, [p for p in self.dialogs if p.broadcast and not p.public], "請選擇來源", selected[0]),
            (self.target, [p for p in self.dialogs if p.forum and not p.public], "請選擇目的地", selected[1]),
        ):
            combo.blockSignals(True)
            combo.clear()
            combo.addItem(label, None)
            for peer in peers:
                combo.addItem(f"{peer.title}（{peer.id}）", peer)
                if old and peer.id == old.id:
                    combo.setCurrentIndex(combo.count() - 1)
            combo.blockSignals(False)
        self.listed.setText(f"已載入 {len(self.dialogs)} 個對話。目的地只列私人且已開啟 Topics 的群組。")
        self.load_topic_options()
        self.load_dates()
        self.set_status(100, "已重新載入對話。")

    def show_dialogs(self):
        dialog = QDialog(self)
        dialog.setWindowTitle("帳號可見的頻道和群組")
        dialog.resize(700, 440)
        layout = QVBoxLayout(dialog)
        display = QPlainTextEdit()
        display.setReadOnly(True)
        display.setPlainText("\n".join(
            f"{'公開' if p.public else '私人'}{' Topics 群組' if p.forum else '頻道' if p.broadcast else '群組（未開啟 Topics）'}"
            f"　{p.title}（{p.id}）" for p in self.dialogs
        ) or "目前沒有清單。")
        layout.addWidget(display)
        close = QDialogButtonBox(QDialogButtonBox.StandardButton.Close)
        close.rejected.connect(dialog.reject)
        layout.addWidget(close)
        dialog.exec()

    def get_source(self):
        source = self.source.currentData()
        if not self.engine or not source:
            raise ValueError("請先登入並選擇來源頻道。")
        return source

    def get_pair(self):
        source = self.get_source()
        target = self.target.currentData()
        if not target:
            raise ValueError("請選擇目的地私人 Topics 群組。")
        self.engine.pair(source, target)
        return source, target

    def dates(self):
        def midnight(widget, offset=0):
            value = widget.date().toPython()
            return (datetime.combine(value, datetime.min.time(), TAIPEI) + timedelta(days=offset)).astimezone(UTC)
        return (midnight(self.scan_start) if self.start_enabled.isChecked() else None,
                midnight(self.scan_end, 1) if self.end_enabled.isChecked() else None)

    def load_dates(self, *_):
        source = self.source.currentData()
        if not source or not self.engine:
            return
        start, end = self.store.current_range(self.engine.scope(source))
        for value, check, widget, offset in (
            (start, self.start_enabled, self.scan_start, 0), (end, self.end_enabled, self.scan_end, 1),
        ):
            check.blockSignals(True)
            widget.blockSignals(True)
            check.setChecked(bool(value))
            if value:
                local = datetime.fromisoformat(value).astimezone(TAIPEI).date() - timedelta(days=offset)
                widget.setDate(QDate(local.year, local.month, local.day))
            check.blockSignals(False)
            widget.blockSignals(False)
        self.scan_status()

    def ensure_scan_range(self, source):
        expected = [value.isoformat() if value else None for value in self.dates()]
        if list(self.store.current_range(self.engine.scope(source))) != expected:
            raise ValueError("日期範圍已變更，請先掃描目前範圍。")

    def scan_status(self, *_):
        if not getattr(self, "engine", None) or not self.source.currentData():
            return
        start, end = self.dates()
        from .store import dump
        span = dump([start.isoformat() if start else None, end.isoformat() if end else None])
        scope = self.engine.scope(self.source.currentData())
        state = self.store.range_state(scope, span)
        last = local_date(state["scanned_at"]) if state and state["scanned_at"] else "尚無"
        resume = "，可接續前次掃描" if state and state["cursor"] is not None else ""
        self.scan_history_status.setText(f"此日期範圍上次完成：{last}｜歷史累計 {self.store.count(scope)} 則{resume}")

    async def clear_ocr(self):
        source = self.get_source()
        await self.confirm_check("清除本來源 OCR 索引", "清除本機 OCR 文字與快取。已複製紀錄與 Telegram 內容會保留。")
        self.store.clear_ocr(self.engine.scope(source))
        self.engine.reclassify(source)
        self.set_status(100, "已清除本來源 OCR 索引。")

    async def scan(self):
        source = self.get_source()
        ocr = None
        self.store.set_setting("ocr-language", self.ocr.currentText())
        self.store.set_setting("ocr-device", self.device.currentText())
        self.store.set_setting("scan-media", "1" if self.media.isChecked() else "0")
        self.store.set_setting("scan-short", "1" if self.short.isChecked() else "0")
        if self.ocr.currentIndex():
            import importlib.util
            if importlib.util.find_spec("easyocr") is None:
                raise ValueError("尚未安裝 OCR，請執行 install-ocr.bat。")
            models = self.locations.path("models")
            models.mkdir(parents=True, exist_ok=True)
            loop = asyncio.get_running_loop()
            ocr = OCR(self.ocr.currentText(), self.device.currentText(), models,
                      lambda label: loop.call_soon_threadsafe(self.set_status, None, label))
        self.engine.semantic, self.engine.semantic_error = None, ""
        model = self.semantic_path.text().strip()
        if model:
            from importlib.util import find_spec
            if find_spec("sentence_transformers") is None:
                raise ValueError("請在本工具的 venv 安裝 requirements-semantic.txt。")
            from .semantic import LocalSemantic
            path = Path(model)
            if not path.is_absolute():
                raise ValueError("本機語意模型需使用絕對路徑。")
            self.engine.semantic = LocalSemantic(path, self.device.currentText())
        self.store.set_setting("semantic-model", model)
        start, end = self.dates()
        await self.engine.scan(
            source, self.control, incremental=not self.full.isChecked(), start=start, end=end,
            media=self.media.isChecked() or bool(ocr), short=self.short.isChecked(), ocr=ocr,
            recognize=self.recognize.isChecked(),
        )
        if ocr:
            device = ocr.actual_device if ocr.reader else "使用既有快取或沒有可供 OCR 的圖片"
            self.set_status(100, f"{self.status.text()}｜OCR：{device}。")
        self.scan_status()
        self.tabs.setCurrentIndex(1)

    async def reclassify_cached(self):
        source = self.get_source()
        self.engine.reclassify(source)
        self.set_status(100, "已用目前規則重新分類本機資料。")

    def load_topic_options(self, *_):
        source = self.source.currentData()
        if not source or not self.engine:
            return
        scope = self.engine.scope(source)
        widgets = (self.topic_mode, self.topic_min)
        for widget in widgets:
            widget.blockSignals(True)
        target = self.target.currentData()
        mode, minimum = self.store.topic_options(scope, target.id if target else None)
        self.topic_mode.setCurrentIndex(max(0, self.topic_mode.findData(mode)))
        self.topic_min.setValue(minimum)
        for widget in widgets:
            widget.blockSignals(False)

    def save_topic_options(self, *_):
        source = self.source.currentData()
        if not source or not self.engine:
            return
        scope = self.engine.scope(source)
        target = self.target.currentData()
        self.store.save_topic_options(scope, target.id if target else None,
                                      self.topic_mode.currentData(), self.topic_min.value())
        if target:
            self.engine.dry_plans.pop(self.engine.pair(source, target), None)
        self.refresh_preview()

    def category_counts(self):
        counts = Counter(primary_category(label, row) for msg, label, row in self.rows if not msg.service)
        total = sum(counts.values())
        return {"已分類": total - counts[PENDING], "待分類": counts[PENDING], "各分類": dict(counts)}

    def show_summary(self, title, data, parent=None):
        dialog = QDialog(parent or self)
        dialog.setWindowTitle(title)
        dialog.resize(690, 550)
        layout = QVBoxLayout(dialog)
        primary = QPlainTextEdit()
        primary.setReadOnly(True)
        lines = []
        categories = data.get("各分類", data.get("各分類訊息數量", {}))
        for name, value in data.items():
            if name in {"各分類", "各分類訊息數量", "分類比例", "各分類比例（%）"}:
                continue
            if isinstance(value, list):
                visible = value[:150]
                text = "\n".join("｜".join(map(str, item.values())) if isinstance(item, dict) else str(item)
                                 for item in visible)
                if len(value) > len(visible):
                    text += f"\n另有 {len(value) - len(visible)} 筆，可在預覽或匯出檔查閱。"
                lines.append(f"{name}（{len(value)}）\n{text}" if value else f"{name}：0")
            elif isinstance(value, dict):
                lines.append(f"{name}：" + "、".join(f"{k} {v}" for k, v in value.items()))
            else:
                lines.append(f"{name}：{value}")
        primary.setPlainText("\n".join(lines))
        layout.addWidget(primary)
        total = sum(categories.values())
        for name, value in sorted(categories.items(), key=lambda row: (-row[1], row[0]))[:10]:
            bar = QProgressBar()
            bar.setRange(0, max(1, total))
            bar.setValue(value)
            bar.setFormat(f"{name}　{value} 則（%p%）")
            layout.addWidget(bar)
        dialog.setAttribute(Qt.WidgetAttribute.WA_DeleteOnClose)
        dialog.open()

    def refresh_preview(self, *_):
        source = self.source.currentData()
        target = self.target.currentData()
        self.rows = self.engine.rows(source, target) if source and self.engine else []
        self.fill_facets()
        self.filter_preview()
        self.refresh_gate()

    def refresh_gate(self):
        if not hasattr(self, "live_button") or self.restart_required:
            return
        source, target = self.source.currentData(), self.target.currentData()
        pair = self.engine.pair(source, target) if source and target and self.engine else None
        live = False
        if pair:
            try:
                live = self.store.can_live(pair)
            except ValueError:
                pass
        if not self.task or self.task.done():
            self.live_button.setEnabled(live)
            self.retry_button.setEnabled(bool(pair and self.store.get_run(pair)))
        self.gate.setText("獨立測試已通過。正式複製仍需要目前計畫的 Dry Run 與兩次確認。" if live else
                          "正式複製尚未解鎖。請使用獨立測試頻道及群組測試並驗證。")

    @staticmethod
    def facets_for(msg, label, row):
        mime = msg.media.get("mime", "")
        kind = msg.media.get("kind")
        media = ("圖片" if kind == "photo" or mime.startswith("image/") else "影片" if mime.startswith("video/")
                 else "PDF" if mime == "application/pdf" else "其他附件" if kind else "無附件")
        return {"topic": primary_category(label, row) if row["status"] == "sent" else "",
                "country": label.country, "city": label.city or label.region, "media": media}

    def fill_facets(self):
        values = [self.facets_for(*row) for row in self.rows]
        for key, combo in self.facets.items():
            saved = combo.currentText()
            combo.blockSignals(True)
            combo.clear()
            combo.addItem("全部")
            combo.addItems(sorted({item[key] for item in values if item[key]}))
            combo.setCurrentIndex(max(0, combo.findText(saved)))
            combo.blockSignals(False)

    async def reclass_dialog(self):
        from .reclass_dialog import ReclassDialog
        source, target = self.get_pair()
        selected = {self.model.rows[index.row()][0].id for index in self.table.selectionModel().selectedRows()}
        dialog = ReclassDialog(self, source, target, selected)
        # Queue the initial read-only refresh after the modal opens.
        from PySide6.QtCore import QTimer
        QTimer.singleShot(0, lambda: dialog.start(dialog.reload_topics))
        try:
            await self.wait_dialog(dialog)
        except Cancelled:
            pass
        finally:
            dialog.deleteLater()

    def filter_preview(self, *_):
        query = normal(self.search.text().strip())
        rows = []
        for msg, label, row in self.rows:
            status = row["status"]
            states = {
                0: True, 1: not msg.service and (status in {"failed", "blocked"} or bool(
                    row["result"] and json.loads(row["result"])["問題"])),
                2: status == "sent", 3: status is None and not msg.service, 4: status == "sent" and not row["result"],
                5: status == "uncertain", 6: primary_category(label, row) == PENDING and not msg.service,
            }
            if not states[self.state_filter.currentIndex()] or label.score * 100 < self.confidence.value():
                continue
            facets = self.facets_for(msg, label, row)
            if any(box.currentIndex() > 0 and box.currentText() != facets[key] for key, box in self.facets.items()):
                continue
            if query and query not in normal(" ".join([
                str(msg.id), msg.text, *msg.links, primary_category(label, row), label.city, label.region, label.country, msg.media.get("name", ""), msg.evidence.get("OCR", ""),
            ])):
                continue
            rows.append((msg, label, row))
        self.model.replace(rows)
        self.count.setText(f"顯示 {len(rows)}／{len(self.rows)} 則")
        self.details.clear()

    def show_details(self, *_):
        selected = self.table.selectionModel().selectedRows()
        if not selected:
            self.details.clear()
            return
        msg, label, row = self.model.rows[selected[0].row()]
        result = json.loads(row["result"]) if row["result"] else ""
        self.details.setPlainText(
            f"{msg.original_link}\n{msg.text}\n\n目前話題：{primary_category(label, row)}｜分類建議：{label.topic}（{label.score:.0%}）\n"
            f"候選地點：{'、'.join(label.candidates)}\n依據：{'、'.join(label.reasons)}\n連結：{'、'.join(msg.links)}\n"
            f"連結來源：{'、'.join(msg.evidence.get('連結來源', []))}\n"
            f"Telegram 預覽：{msg.evidence.get('預覽', '')}\n"
            f"網址判定：{json.dumps(msg.evidence.get('網址解析', {}), ensure_ascii=False)}\n"
            f"附件：{json.dumps(msg.media, ensure_ascii=False)}\n"
            f"相簿：{msg.album or '無'}（{sum(m.album == msg.album for m, _, _ in self.rows) if msg.album else 0} 張／件）\n"
            f"OCR（{msg.evidence.get('OCR裝置', '')}）：{msg.evidence.get('OCR', '')}\n"
            f"來源回覆 ID：{msg.reply or '無'}\n"
            f"擷取狀態：{msg.evidence.get('擷取狀態', '')} {msg.evidence.get('短網址狀態', '')}\n"
            f"目的地 ID：{row['dest'] or '—'}　{row['note'] or ''}\n"
            f"{json.dumps(result, ensure_ascii=False, indent=2) if result else ''}"
        )

    async def preview_album(self):
        source = self.get_source()
        selection = self.table.selectionModel().selectedRows()
        if not selection:
            raise ValueError("請先選取一則圖片或相簿訊息。")
        selected = self.model.rows[selection[0].row()][0]
        album = [msg for msg, _, _ in self.store.items(self.engine.scope(source))
                 if msg.id == selected.id or (selected.album and msg.album == selected.album)]
        cache = self.locations.path("thumbnails")
        temp = self.locations.path("temp")
        cache.mkdir(parents=True, exist_ok=True)
        temp.mkdir(parents=True, exist_ok=True)
        current = await self.engine.read(self.control, lambda: self.api.refresh(source))
        if current.public or not current.broadcast:
            raise ValueError("只可預覽選取的私人來源頻道。")
        ids = [msg.id for msg in album]
        visible = await self.engine.read(self.control, lambda: self.api.get(current, ids))
        dialog = QDialog(self)
        dialog.setWindowTitle(f"原始圖片／相簿 · {len(album)} 則")
        dialog.resize(830, 680)
        layout = QVBoxLayout(dialog)
        grid_widget = QWidget()
        grid = QGridLayout(grid_widget)
        for index, original in enumerate(album):
            await self.control.checkpoint()
            message = visible.get(original.id)
            pixmap = QPixmap()
            if message and not message.protected and message.media.get("kind") in {"photo", "document"}:
                cache_key = f"{self.api.account}-{source.id}-{message.id}-{message.media.get('id', 0)}.png"
                path = cache / cache_key
                if not path.is_symlink() and not pixmap.load(str(path)):
                    data = await self.engine.read(self.control, lambda mid=message.id: self.api.thumbnail(current, mid))
                    if data:
                        try:
                            await asyncio.to_thread(self.save_thumbnail, data, temp, path)
                            pixmap.load(str(path))
                        except (OSError, ValueError):
                            pass
            item = QLabel()
            item.setAlignment(Qt.AlignmentFlag.AlignCenter)
            if pixmap.isNull():
                item.setText("無可用縮圖")
            else:
                item.setPixmap(pixmap.scaled(250, 250, Qt.AspectRatioMode.KeepAspectRatio,
                                                Qt.TransformationMode.SmoothTransformation))
            item.setToolTip(f"來源 {original.id}｜{original.media.get('name') or original.media.get('kind', '')}")
            grid.addWidget(item, index // 3, index % 3)
            self.set_status(int((index + 1) / len(album) * 100), f"縮圖 {index + 1}/{len(album)}")
        scroll = QScrollArea()
        scroll.setWidgetResizable(True)
        scroll.setWidget(grid_widget)
        layout.addWidget(scroll)
        dialog.setAttribute(Qt.WidgetAttribute.WA_DeleteOnClose)
        dialog.open()

    @staticmethod
    def save_thumbnail(raw, temp, path):
        from tempfile import NamedTemporaryFile

        from PIL import Image, ImageOps
        with Image.open(io.BytesIO(raw)) as image:
            preview = ImageOps.exif_transpose(image)
            preview.thumbnail((550, 550))
            with NamedTemporaryFile(dir=temp, suffix=".png", delete=False) as intermediate:
                preview.save(intermediate, format="PNG")
        partial = Path(intermediate.name)
        try:
            with path.open("xb") as output:
                output.write(partial.read_bytes())
        except FileExistsError:
            pass
        finally:
            partial.unlink(missing_ok=True)

    def edit_name(self, title, label, value=""):
        name, ok = QInputDialog.getText(self, title, label, text=value)
        if not ok:
            return None
        name = name.strip()
        if not name or len(name.encode("utf-16-le")) // 2 > 128 or any(ord(c) < 32 for c in name):
            QMessageBox.warning(self, "分類名稱無效", "主題名稱需要 1～128 個 UTF-16 字元，不可含控制字元。")
            return None
        return name

    def assign(self):
        selected = [self.model.rows[index.row()][0].id for index in self.table.selectionModel().selectedRows()]
        if not selected:
            QMessageBox.information(self, "請選擇訊息", "可以選擇多則訊息。選取相簿的任一成員會調整整組。")
            return
        names = sorted({label.topic for _, label, _ in self.rows} | {PENDING})
        name, ok = QInputDialog.getItem(self, "指定主題", "請選擇或輸入新的主題名稱", names, 0, True)
        name = name.strip()
        if ok and name and len(name.encode("utf-16-le")) // 2 <= 128 and all(ord(c) >= 32 for c in name):
            self.engine.assign(self.get_source(), selected, name)
            self.refresh_preview()

    def edit_rule(self):
        if not self.engine or not self.source.currentData():
            return
        source = self.get_source()
        scope = self.engine.scope(source)
        rule = self.edit_name("新增／修改分類規則", "規則名稱")
        if not rule:
            return
        terms, replacement = self.store.rules(scope).get(rule, ("", None))
        terms, ok = QInputDialog.getMultiLineText(
            self, "分類關鍵字", "以逗號或換行分隔，留空可移除此自訂關鍵字。", terms,
        )
        if ok:
            self.store.save_rule(scope, rule, terms[:8000], replacement)
            self.engine.reclassify(source)
            self.refresh_preview()

    def merge(self):
        names = sorted({label.topic for _, label, _ in self.rows} - {PENDING})
        if not names:
            return
        old, ok = QInputDialog.getItem(self, "合併分類", "要併入其他分類的主題", names, 0, False)
        if not ok:
            return
        new = self.edit_name("合併分類", "要保留的主題，可輸入新名稱")
        if not new or new == old:
            return
        try:
            self.engine.merge(self.get_source(), {old}, new)
        except ValueError as exc:
            QMessageBox.warning(self, "無法合併", str(exc))
        self.refresh_preview()

    def browse(self):
        chosen = QFileDialog.getExistingDirectory(self, "選擇本機或 NAS 資料夾", self.output.text())
        if chosen:
            self.output.setText(chosen)

    async def relocate(self):
        choices = {
            "運作中的 SQLite（本機檔案）": "database", "OCR 模型": "models", "圖片縮圖": "thumbnails",
            "圖片暫存": "temp", "新備份輸出": "backup", "新報告輸出": "reports",
        }
        label = await self.ask("管理儲存位置", "資料類型", choices=choices)
        key = choices[label]
        new = await self.ask("設定新路徑", f"目前：{self.locations.path(key)}\n"
                             "輸入新絕對路徑。SQLite 必須包含檔名。")
        await self.confirm_check("確認資料位置", f"{label} → {new}\n"
                                 "SQLite、模型及縮圖將先複製驗證，來源檔案會保留。")
        if key == "database":
            self.locations.switch(key, new.strip(), self.store)
            self.restart_required = True
            self.set_status(100, "資料庫複製及驗證完成。請關閉工具，重新啟動以使用新位置。")
        else:
            await asyncio.to_thread(self.locations.switch, key, new.strip())
            if key == "backup":
                self.output.setText(str(self.locations.path(key)))
                self.store.set_setting("output", self.output.text())
            if key == "reports":
                self.report_output.setText(str(self.locations.path(key)))
                self.store.set_setting("report-output", self.report_output.text())
            self.set_status(100, "已更新儲存位置。")

    def output_folder(self, kind):
        entry = self.output if kind == "backup" else self.report_output
        path = entry.text().strip()
        if not path or not Path(path).is_absolute():
            raise ValueError("請輸入本機或 NAS 輸出資料夾的絕對路徑。")
        self.store.set_setting("output" if kind == "backup" else "report-output", path)
        return new_output(path, kind)

    async def backup(self, resume=False):
        source = self.get_source()
        self.ensure_scan_range(source)
        if not self.store.scan_state(self.engine.scope(source))[1]:
            raise ValueError("請先完成來源掃描。")
        if resume:
            folder = Path(await self.pick_folder("選擇未完成的備份資料夾", self.output.text()))
        else:
            folder = self.output_folder("backup")
        marker = folder / "未完成.txt"
        if not resume:
            from .backup import free_after_path
            await asyncio.to_thread(free_after_path, folder)
            marker.write_text("備份尚未完成。", encoding="utf-8")
            rows = self.engine.rows(source)
            await asyncio.to_thread(write_report, folder, rows, prefix="inventory")
            self.store.backup(folder / "state.sqlite")
        if resume or self.archive.isChecked():
            manifest = await self.engine.archive_media(
                source, folder, self.control, hash_files=self.hash_files.isChecked(), resume=resume,
            )
            saved_manifest = folder / "attachments.json"
            if saved_manifest.exists():
                if saved_manifest.is_symlink() or json.loads(saved_manifest.read_text(encoding="utf-8")) != manifest:
                    raise ValueError("已有不同的備份附件清單，原檔保留。")
            else:
                atomic_json(saved_manifest, manifest)
            unsuccessful = sum(item["狀態"] != "已備份" for item in manifest)
        else:
            unsuccessful = 0
        marker.unlink()
        self.set_status(100, f"備份輸出完成，未備份附件 {unsuccessful} 則。")
        self.append(str(folder))

    async def confirm_check(self, title, body, parent=None):
        dialog = QDialog(parent or self)
        dialog.setWindowTitle(title)
        dialog.setModal(True)
        layout = QVBoxLayout(dialog)
        description = QLabel(body)
        description.setTextFormat(Qt.TextFormat.PlainText)
        description.setWordWrap(True)
        layout.addWidget(description)
        check = QCheckBox("我已核對上述資料並確認繼續")
        layout.addWidget(check)
        buttons = QDialogButtonBox(QDialogButtonBox.StandardButton.Ok | QDialogButtonBox.StandardButton.Cancel)
        submit = buttons.button(QDialogButtonBox.StandardButton.Ok)
        submit.setText("確認")
        submit.setEnabled(False)
        check.toggled.connect(submit.setEnabled)
        buttons.accepted.connect(dialog.accept)
        buttons.rejected.connect(dialog.reject)
        layout.addWidget(buttons)
        try:
            await self.wait_dialog(dialog)
            if not check.isChecked():
                raise Cancelled()
        finally:
            dialog.deleteLater()

    async def confirm(self, source, target, mode):
        pair = self.engine.pair(source, target)
        rows = self.engine.rows(source, target)
        if self.engine.dry_plans.get(pair) != self.engine.plan_digest(source, target, rows):
            raise ValueError("請先對目前的掃描與分類執行 Dry Run。")
        info = await self.engine.read(self.control, lambda: self.api.refresh(target))
        self.engine.pair(source, info)
        numbers = await self.engine.dry_summary(source, target, rows, self.control)
        count = info.participants
        if count is None:
            count = await self.engine.read(self.control, lambda: self.api.member_count(source, info))
        if count is None:
            count = "Telegram 未提供，請在 Telegram 手動核對"
        await self.confirm_check(
            "核對 Telegram 複製兩端",
            f"來源：{source.title}（私人廣播頻道，ID {source.id}）\n"
            f"目的地：{info.title}（私人 Topics 群組，ID {info.id}）\n"
            f"目的地成員：{count}\n"
            f"預計新增 {numbers['預計新增']} 則，重複略過 {numbers['預計重複略過']} 則，"
            f"已知失敗／不可轉傳 {numbers['已知失敗'] + numbers['不可轉傳']} 則，"
            f"待確認 {numbers['待確認送出']} 則。\n來源資料維持唯讀。請確認該群組的成員可看到複製內容。",
        )
        if mode == LIVE:
            await self.confirm_check("正式複製第二次確認", f"即將把旅遊訊息正式複製至 {info.title}。")
        return self.engine.confirmation(source, target, mode)

    async def migrate(self, mode, retry=False):
        source, target = self.get_pair()
        self.ensure_scan_range(source)
        if mode == DRY:
            result = await self.engine.migrate(source, target, ctl=self.control)
            folder = self.output_folder("dry-run")
            await asyncio.to_thread(write_dry_run, folder, result)
            self.append(str(folder))
            self.show_summary("Dry Run 模擬結果", {**result, "輸出位置": str(folder)})
            return
        if mode == LIVE and not self.store.can_live(self.engine.pair(source, target)):
            raise ValueError("請先通過獨立測試複製與完整性驗證。")
        confirmation = await self.confirm(source, target, mode)
        try:
            await self.engine.migrate(source, target, mode, confirmation, self.control, retry)
        except (ValueError, Cancelled):
            await self.export_pair(source, target)
            raise
        await self.verify()

    async def retry(self):
        source, target = self.get_pair()
        pair = self.engine.pair(source, target)
        run = self.store.get_run(pair)
        if not run:
            raise ValueError("這組聊天尚未有搬移紀錄。")
        await self.migrate(run["mode"], retry=True)

    async def export_pair(self, source, target):
        pair = self.engine.pair(source, target)
        skips = int(self.store.setting(f"skips:{pair}") or "0")
        folder = self.output_folder("verification")
        new = self.store.setting(f"new-sends:{pair}")
        from .reclassify import Journal, counts, history_rows
        from .report import write_operation_report
        reclassified = Journal(self.store).history(pair)
        result = await asyncio.to_thread(
            write_report, folder, self.engine.rows(source, target), target, skips,
            history=self.store.total_sent(pair), current=int(new) if new else None,
            reclassification=counts(reclassified[0]) if reclassified else None,
        )
        if reclassified:
            await asyncio.to_thread(write_operation_report, folder, "reclassification-history",
                counts(reclassified[0]), [line for op in reclassified for line in history_rows(op)])
        self.append(str(folder))
        self.append(json.dumps(result, ensure_ascii=False, indent=2))
        return result

    async def verify(self):
        source, target = self.get_pair()
        try:
            checked, correct, tested = await self.engine.verify(source, target, self.control)
        except Exception:
            await self.export_pair(source, target)
            raise
        result = await self.export_pair(source, target)
        outcome = (f"完整性欄位相符 {correct}/{checked} 則，失敗 {result['失敗數量']} 則，"
                   f"受限制 {result['不可轉傳／受限制數量']} 則，待確認 {result['待確認送出數量']} 則。")
        run = self.store.get_run(self.engine.pair(source, target))
        if run and run["mode"] == TEST:
            outcome += (" 獨立測試已通過。請選擇與測試完全不同的正式來源及目的地後執行 Dry Run。"
                        if tested else " 尚未滿足獨立測試解鎖條件。")
        self.set_status(100, outcome)
        self.append(outcome)
        self.show_summary("完整性驗證結果", result)

    def closeEvent(self, event):
        if self.task and not self.task.done():
            self.cancel()
            event.ignore()
        else:
            event.accept()
