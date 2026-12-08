import asyncio

from PySide6.QtCore import Qt
from PySide6.QtGui import QPixmap
from PySide6.QtWidgets import (
    QAbstractItemView,
    QCheckBox,
    QComboBox,
    QDialog,
    QFormLayout,
    QGridLayout,
    QHBoxLayout,
    QLabel,
    QLineEdit,
    QPlainTextEdit,
    QPushButton,
    QScrollArea,
    QTableWidget,
    QTableWidgetItem,
    QVBoxLayout,
    QWidget,
)

from .classify import normal
from .engine import Cancelled, Control
from .reclassify import Reclassifier, counts, history_rows
from .report import write_operation_report


class ReclassDialog(QDialog):
    def __init__(self, window, source, target, selected):
        super().__init__(window)
        self.window, self.source, self.target = window, source, target
        self.service = Reclassifier(window.engine)
        self.pair = self.service.pair(source, target)
        self.store = window.store
        self.task = self.control = self.preview = None
        self.topics, self.proposed, self.plan = {}, None, None
        self.action_buttons = []
        self.setWindowTitle("重新分類已搬移訊息")
        self.setModal(True)
        self.resize(1100, 790)
        layout = QVBoxLayout(self)
        heading = QLabel(f"{source.title} → {target.title}（私人 Topics）")
        heading.setTextFormat(Qt.TextFormat.PlainText)
        layout.addWidget(heading)
        self.rows = [r for r in self.store.items(self.pair[:2], self.pair) if r[2]["status"] == "sent"]
        self.table = QTableWidget(0, 5)
        self.table.setHorizontalHeaderLabels(["來源 ID", "文字／附件", "目前話題", "目的地 ID", "相簿"])
        self.table.setSelectionMode(QAbstractItemView.SelectionMode.ExtendedSelection)
        self.table.setSelectionBehavior(QAbstractItemView.SelectionBehavior.SelectRows)
        self.table.setEditTriggers(QAbstractItemView.EditTrigger.NoEditTriggers)
        self.table.setColumnWidth(1, 320)
        self.table.setColumnWidth(2, 175)
        self.table.itemSelectionChanged.connect(self.selection_changed)
        layout.addWidget(self.table, 3)
        self.text = QPlainTextEdit(readOnly=True)
        self.text.setPlaceholderText("選取訊息以查看原文、附件、連結和搬移狀態。")
        layout.addWidget(self.text, 1)
        self.selected_label = QLabel()
        layout.addWidget(self.selected_label)
        form = QFormLayout()
        self.topic_search = QLineEdit()
        self.topic_search.setPlaceholderText("搜尋目的地話題名稱")
        self.topic_search.textChanged.connect(self.fill_topics)
        self.topic = QComboBox()
        self.topic.currentIndexChanged.connect(self.invalidate)
        topic_actions = QHBoxLayout()
        topic_actions.addWidget(self.topic, 1)
        topic_actions.addWidget(self.button("重新整理話題", self.reload_topics))
        topic_actions.addWidget(self.button("新增話題…", self.add_topic))
        form.addRow("話題搜尋", self.topic_search)
        form.addRow("目標話題", topic_actions)
        self.ask_remove = QCheckBox("驗證成功後，詢問是否移除舊話題中的副本")
        form.addRow(self.ask_remove)
        layout.addLayout(form)
        action_row = QHBoxLayout()
        action_row.addWidget(self.button("圖片／相簿預覽", self.preview_album))
        action_row.addWidget(self.button("Dry Run", self.dry))
        self.execute_button = self.button("執行重新分類", self.execute)
        action_row.addWidget(self.execute_button)
        action_row.addWidget(self.button("唯讀核對／差異", self.audit))
        action_row.addWidget(self.button("查看驗證結果", self.latest_result))
        self.close_button = QPushButton("關閉")
        self.close_button.clicked.connect(self.reject)
        action_row.addWidget(self.close_button)
        layout.addLayout(action_row)
        history = QHBoxLayout()
        self.history = QComboBox()
        history.addWidget(self.history, 1)
        history.addWidget(self.button("查看重新分類歷史", self.details))
        history.addWidget(self.button("接續／重試", self.resume))
        history.addWidget(self.button("核對／移除舊副本…", self.cleanup))
        history.addWidget(self.button("放棄未送出組別…", self.abandon))
        layout.addLayout(history)
        self.status = QLabel("先選取訊息及目標話題，再執行 Dry Run。")
        self.status.setWordWrap(True)
        layout.addWidget(self.status)
        self.fill_rows(selected)
        self.fill_topics()
        self.load_history()
        self.invalidate()

    def button(self, name, callback):
        button = QPushButton(name)
        button.clicked.connect(lambda: self.start(callback))
        self.action_buttons.append(button)
        return button

    def start(self, callback):
        if self.task:
            return
        self.control = Control(lambda _, label: self.status.setText(label))
        self.task = asyncio.create_task(self.run(callback))

    async def run(self, callback):
        self.set_busy(True)
        try:
            await callback()
        except Cancelled:
            self.status.setText("已取消。若曾送出請求，請從歷史紀錄接續核對。")
        except ValueError as exc:
            self.status.setText(str(exc))
        except Exception as exc:
            self.status.setText(f"作業未完成（{type(exc).__name__}）。請查詢歷史紀錄。")
        finally:
            self.task = None
            self.load_history()
            self.set_busy(False)

    def set_busy(self, busy):
        for widget in (*self.action_buttons, self.table, self.topic, self.topic_search, self.ask_remove, self.history):
            widget.setEnabled(not busy)
        self.close_button.setText("取消目前作業" if busy else "關閉")
        self.execute_button.setEnabled(not busy and self.plan is not None)

    def reject(self):
        if self.task:
            self.control.cancelled = True
            self.status.setText("已要求取消，等待安全檢查點。")
        else:
            super().reject()

    def invalidate(self, *_):
        self.plan = None
        self.execute_button.setEnabled(False)

    def fill_rows(self, selected):
        self.table.blockSignals(True)
        self.table.setRowCount(len(self.rows))
        for index, (message, label, row) in enumerate(self.rows):
            title = self.topics.get(row["topic"], (row["sent_category"] or label.topic,))[0]
            values = (message.id, message.text.splitlines()[0] if message.text else message.media.get("name", ""),
                      title, row["dest"], message.album or "")
            for column, value in enumerate(values):
                self.table.setItem(index, column, QTableWidgetItem(str(value)))
            if message.id in selected:
                from PySide6.QtCore import QItemSelectionModel
                self.table.selectionModel().select(self.table.model().index(index, 0),
                    QItemSelectionModel.SelectionFlag.Select | QItemSelectionModel.SelectionFlag.Rows)
        self.table.blockSignals(False)
        self.selection_changed()

    def selected(self):
        selected = [self.rows[index.row()] for index in self.table.selectionModel().selectedRows()]
        albums = {m.album for m, _, _ in selected if m.album}
        ident = {m.id for m, _, _ in selected}
        return [r for r in self.rows if r[0].id in ident or r[0].album in albums]

    def selection_changed(self):
        self.invalidate()
        rows = self.selected()
        self.selected_label.setText(f"已選 {len(rows)} 則，含 {len({m.album for m, _, _ in rows if m.album})} 組完整相簿")
        if not rows:
            self.text.clear()
            return
        msg, label, row = rows[0]
        name = self.topics.get(row["topic"], (row["sent_category"] or label.topic,))[0]
        self.text.setPlainText(f"目前：{name} · 已搬移 · 目的地 ID {row['dest']}\n{msg.original_link}\n"
                               f"{msg.media.get('name', '')}\n{msg.text}\nOCR：{msg.evidence.get('OCR', '')}")

    def fill_topics(self, *_):
        previous = self.topic.currentData()
        self.topic.blockSignals(True)
        self.topic.clear()
        self.topic.addItem("請選擇目標話題", None)
        query = normal(self.topic_search.text().strip())
        for mid, (name, closed) in sorted(self.topics.items(), key=lambda row: normal(row[1][0])):
            if not closed and query in normal(name):
                self.topic.addItem(f"{name}（{mid}）", (mid, name))
        if self.proposed:
            self.topic.addItem(f"待建立 · {self.proposed}", (None, self.proposed))
        index = self.topic.findData(previous)
        self.topic.setCurrentIndex(max(0, index))
        self.topic.blockSignals(False)
        self.invalidate()

    async def reload_topics(self):
        selected = {m.id for m, _, _ in self.selected()}
        self.topics = await self.window.engine.read(self.control,
            lambda: self.window.api.forum_topics(self.source, self.target))
        self.fill_topics()
        self.fill_rows(selected)
        self.status.setText(f"已載入 {len(self.topics)} 個目的地話題。")

    async def add_topic(self):
        name = (await self.window.ask("新增目標話題", "話題會在正式確認重新分類後建立。", parent=self)).strip()
        if not name or len(name.encode("utf-16-le")) // 2 > 128:
            raise ValueError("話題名稱需要 1～128 個 UTF-16 字元。")
        self.proposed = name
        self.fill_topics()
        self.topic.setCurrentIndex(self.topic.count() - 1)

    async def dry(self):
        choice = self.topic.currentData()
        if choice is None:
            raise ValueError("請先選擇或新增目標話題。")
        ids = [m.id for m, _, _ in self.selected()]
        key, data = await self.service.prepare(self.source, self.target, ids, *choice, self.control)
        self.plan = (key, data)
        rows = [{"舊話題": b["old_name"], "來源訊息 ID": [i["id"] for i in b["items"]],
                 "目前目的地訊息 ID": [i["old"] for i in b["items"]]} for b in data["batches"]]
        self.window.show_summary("重新分類 Dry Run", {"目標話題": data["name"], "預計建立新話題": data["topic"] is None,
                 "重新分類組數": len(rows), "重複略過": len(data["skipped"]), "明細": rows}, parent=self)
        self.status.setText("Dry Run 完成。可確認並執行重新分類。")

    async def execute(self):
        if self.plan is None:
            raise ValueError("請先執行 Dry Run。")
        key, data = self.plan
        total = sum(len(b["items"]) for b in data["batches"])
        await self.window.confirm_check("確認重新分類",
            f"來源：{self.source.title}\n目的地：{self.target.title}\n新話題：{data['name']}\n"
            f"將轉傳 {total} 則並讀回驗證。原話題副本預設保留。", parent=self)
        self.plan = None
        op = await self.service.begin(self.source, self.target, key, self.control,
                                      confirmed=True, ask_remove=self.ask_remove.isChecked())
        self.preview = op["id"]
        if op["data"]["ask_remove"] and not op["active"] and counts(op)["成功重新分類數量"]:
            await self.cleanup_operation(op["id"])
        await self.display_result(self.service.journal.get(self.pair, op["id"]))

    def load_history(self):
        current = self.preview or self.history.currentData()
        self.history.clear()
        self.history.addItem("選擇重新分類歷史紀錄", None)
        for op in self.service.journal.history(self.pair):
            state = "尚未完成" if op["active"] else "操作已結束"
            from .model import local_date
            self.history.addItem(f"{local_date(op['created'])} · {op['data']['name']} · {state}", op["id"])
        self.history.setCurrentIndex(max(0, self.history.findData(current)))
        self.preview = None

    def operation(self):
        ident = self.history.currentData()
        if not ident:
            raise ValueError("請先選擇歷史紀錄。")
        return ident

    async def display_result(self, op, *, export=True):
        summary = counts(op)
        rows = history_rows(op)
        if export:
            fresh = await self.service.verify_current(self.source, self.target, op["id"], self.control)
            by_id = {result["來源 ID"]: result["問題"] for result in fresh}
            for row in rows:
                row["重新驗證"] = by_id.get(row["原始訊息 ID"])
            summary["重新驗證通過"] = sum(not result["問題"] for result in fresh)
            summary["重新驗證不符"] = sum(bool(result["問題"]) for result in fresh)
            folder = self.window.output_folder("reclassification")
            await asyncio.to_thread(write_operation_report, folder, "reclassification", summary, rows)
            summary["輸出位置"] = str(folder)
        compact = [{"來源": row["原始訊息 ID"], "舊副本": row["原目的地訊息 ID"],
                    "新副本": row["新目的地訊息 ID"], "狀態": row["狀態"],
                    "舊副本處理": row["舊副本"], "原因": row["失敗原因"] or row.get("重新驗證") or row["移除說明"] or ""}
                   for row in rows]
        self.window.show_summary("重新分類驗證結果", {**summary, "明細": compact}, parent=self)
        self.status.setText(f"完成 {summary['成功重新分類數量']} 則，尚未完成 {summary['尚未完成數量']} 則。")
        selected = {m.id for m, _, _ in self.selected()}
        self.rows = [r for r in self.store.items(self.pair[:2], self.pair) if r[2]["status"] == "sent"]
        self.fill_rows(selected)

    async def latest_result(self):
        await self.display_result(self.service.journal.get(self.pair, self.operation()))

    async def details(self):
        await self.display_result(self.service.journal.get(self.pair, self.operation()), export=False)

    async def resume(self):
        op = await self.service.resume(self.source, self.target, self.operation(), self.control)
        self.preview = op["id"]
        await self.display_result(op)

    async def abandon(self):
        ident = self.operation()
        await self.window.confirm_check("放棄未送出組別", "只終止明確未送出的組別。送出結果不明的組別仍保留並等待核對。", parent=self)
        await self.display_result(self.service.abandon_unsent(self.source, self.target, ident))

    async def cleanup_operation(self, ident):
        key, payload, problems = await self.service.prepare_cleanup(self.source, self.target, ident, self.control)
        if not key:
            self.status.setText("沒有可安全移除的舊副本。" + (" " + "；".join(problems) if problems else ""))
            return
        body = "\n".join(f"{row['舊話題']}（{row['舊話題 ID']}） {row['舊副本']} → "
                         f"{row['新話題']}（{row['新話題 ID']}） {row['新副本']}" for row in payload)
        confirm = QDialog(self)
        confirm.setWindowTitle("獨立確認：移除指定舊副本")
        confirm.resize(780, 520)
        layout = QVBoxLayout(confirm)
        text = QPlainTextEdit(readOnly=True)
        text.setPlainText(f"私人目的地：{self.target.title}（{self.target.id}）\n"
                          "以下列出的舊訊息會移除，右側是要保留的主要副本。\n\n" + body +
                          ("\n\n其餘保留：\n" + "\n".join(problems) if problems else ""))
        layout.addWidget(text)
        check = QCheckBox("我確認移除以上明列的目的地舊副本")
        layout.addWidget(check)
        buttons = QHBoxLayout()
        submit = QPushButton("移除指定舊副本")
        submit.setEnabled(False)
        check.toggled.connect(submit.setEnabled)
        submit.clicked.connect(confirm.accept)
        cancel = QPushButton("保留舊副本")
        cancel.clicked.connect(confirm.reject)
        buttons.addWidget(cancel)
        buttons.addWidget(submit)
        layout.addLayout(buttons)
        try:
            await self.window.wait_dialog(confirm)
            await self.service.remove(self.source, self.target, key, self.control, confirmed=check.isChecked())
        except Cancelled:
            self.service.decline_cleanup(key)
            self.status.setText("已保留舊副本。")
        finally:
            confirm.deleteLater()

    async def cleanup(self):
        ident = self.operation()
        await self.cleanup_operation(ident)
        await self.display_result(self.service.journal.get(self.pair, ident))

    async def audit(self):
        result = await self.service.audit(self.source, self.target, self.control)
        rows = result.pop("差異")
        folder = self.window.output_folder("destination-audit")
        await asyncio.to_thread(write_operation_report, folder, "destination-audit", result, rows)
        self.window.show_summary("目的地唯讀核對", {**result, "差異": rows, "輸出位置": str(folder)}, parent=self)

    async def preview_album(self):
        selection = self.table.selectionModel().selectedRows()
        if not selection:
            raise ValueError("請先選取圖片或相簿。")
        picked = self.rows[selection[0].row()][0]
        candidates = [msg for msg, _, _ in self.store.items(self.pair[:2])
                      if msg.id == picked.id or (picked.album and msg.album == picked.album)]
        dialog = QDialog(self)
        dialog.setWindowTitle(f"來源圖片與相簿（{len(candidates)} 則）")
        dialog.resize(850, 680)
        layout = QVBoxLayout(dialog)
        panel = QWidget()
        grid = QGridLayout(panel)
        for index, message in enumerate(candidates):
            await self.control.checkpoint()
            label = QLabel(f"{message.id} · 無縮圖")
            label.setAlignment(Qt.AlignmentFlag.AlignCenter)
            if not message.protected and message.media:
                blob = await self.window.engine.read(self.control,
                    lambda mid=message.id: self.window.api.thumbnail(self.source, mid))
                image = QPixmap()
                if blob and image.loadFromData(blob):
                    label.setPixmap(image.scaled(250, 245, Qt.AspectRatioMode.KeepAspectRatio,
                                                Qt.TransformationMode.SmoothTransformation))
            label.setToolTip(message.media.get("name") or str(message.id))
            grid.addWidget(label, index // 3, index % 3)
        scroll = QScrollArea()
        scroll.setWidgetResizable(True)
        scroll.setWidget(panel)
        layout.addWidget(scroll)
        dialog.setAttribute(Qt.WidgetAttribute.WA_DeleteOnClose)
        dialog.open()
