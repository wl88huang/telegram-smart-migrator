import csv
import hashlib
import html
import json
import mimetypes
import os
import re
from collections import Counter
from pathlib import Path

from .model import PENDING, local_date

COLUMNS = (
    "來源 ID", "原始日期（台北）", "來源日期（UTC）", "來源連結", "分類", "國家", "城市", "地區", "類型", "信心", "依據", "候選地點",
    "文字", "連結", "連結來源", "Telegram 預覽", "附件", "相簿", "回覆來源 ID", "原始屬性", "原始轉傳標頭",
    "搬移時分類", "目的地 Topic ID", "目的地 ID", "目的地連結", "搬移狀態", "處理說明",
    "完整性", "問題", "無法保留", "擷取狀態", "OCR 原文",
)
LABELS = {"sent": "已複製", "failed": "失敗，可重試", "uncertain": "送出待確認",
          "blocked": "受限制／無法轉傳", None: "尚未處理"}


def primary_category(label, row):
    if row["status"] == "sent":
        result = json.loads(row["result"]) if row["result"] else {}
        return result.get("目的地實際話題") or row["sent_category"] or label.topic
    return label.topic


def records(items, target=None):
    for msg, label, row in items:
        checks = json.loads(row["result"]) if row["result"] else {}
        channel = -target.id - 1000000000000 if target else None
        dest_link = f"https://t.me/c/{channel}/{row['topic']}/{row['dest']}" if row["dest"] and channel else ""
        yield dict(zip(COLUMNS, (
            msg.id, local_date(msg.date), msg.date, msg.original_link, primary_category(label, row), label.country, label.city, label.region, label.kind,
            label.score, label.reasons, label.candidates, msg.text, msg.links, msg.evidence.get("連結來源"),
            msg.evidence.get("預覽"), msg.media, msg.album, msg.reply, msg.attributes,
            msg.origin, row["sent_category"], row["topic"], row["dest"], dest_link, "系統服務訊息" if msg.service else LABELS[row["status"]], row["note"],
            checks, checks.get("問題", []), checks.get("無法保留", []),
            {k: v for k, v in msg.evidence.items() if k in {"擷取狀態", "短網址狀態", "OCR裝置", "網址解析"}},
            msg.evidence.get("OCR"),
        )))


def cell(value):
    if value is None:
        return ""
    if isinstance(value, (list, tuple, dict)):
        return json.dumps(value, ensure_ascii=False)
    return str(value)


def csv_cell(value):
    output = cell(value)
    if isinstance(value, str) and (
            output.lstrip().startswith(("=", "+", "-", "@", "＝", "＋", "－", "＠"))
            or output.startswith(("\t", "\n", "\r"))):
        return "'" + output
    return output


def summary(items, skips):
    states = Counter(row["status"] for msg, _, row in items if not msg.service)
    services = sum(msg.service for msg, _, _ in items)
    reasons = Counter(row["note"] for msg, _, row in items
                      if not msg.service and row["status"] in {"failed", "blocked", "uncertain"} and row["note"])
    categories = Counter(primary_category(label, row) for msg, label, row in items if not msg.service)
    checks = [json.loads(row["result"]) for _, _, row in items if row["result"]]
    return {
        "原始訊息總數": len(items),
        "成功複製數量": states["sent"],
        "失敗數量": states["failed"],
        "不可轉傳／受限制數量": states["blocked"],
        "系統服務訊息": services,
        "失敗與限制原因": dict(reasons),
        "本次成功數量": max(0, states["sent"] - skips),
        "歷史累計成功數量": states["sent"],
        "待確認送出數量": states["uncertain"],
        "尚未處理數量": states[None],
        "本次重複略過數量": skips,
        "待分類數量": categories[PENDING],
        "各分類訊息數量": dict(categories),
        "各分類比例（%）": {name: round(count / max(1, len(items) - services) * 100, 1)
                          for name, count in categories.items()},
        "附件完整性檢查": dict(Counter(check["附件"] for check in checks)),
        "可轉傳欄位驗證相符": sum(not check["問題"] for check in checks),
        "完整性比對不符": sum(bool(check["問題"]) for check in checks),
        "已複製待驗證": states["sent"] - len(checks),
        "無法保留的原始屬性": dict(Counter(key for check in checks for key in check.get("無法保留", []))),
    }


def write_report(folder, items, target=None, skips=0, prefix="verification", *,
                 history=None, current=None, reclassification=None):
    items = list(items)
    totals = summary(items, skips)
    if history is not None:
        totals["歷史累計成功數量"] = history
    if current is not None:
        totals["本次成功數量"] = current
    if reclassification is not None:
        totals["最近重新分類統計"] = reclassification
    rows = list(records(items, target))
    with (folder / f"{prefix}.json").open("w", encoding="utf-8") as out:
        json.dump({"統計": totals, "訊息": rows}, out, ensure_ascii=False, indent=2)
    with (folder / f"{prefix}.csv").open("w", encoding="utf-8-sig", newline="") as out:
        writer = csv.writer(out)
        writer.writerow(COLUMNS)
        writer.writerows([csv_cell(row[column]) for column in COLUMNS] for row in rows)
    with (folder / f"{prefix}.html").open("w", encoding="utf-8") as out:
        out.write("""<!doctype html><html lang="zh-Hant"><head><meta charset="utf-8">
<meta http-equiv="Content-Security-Policy" content="default-src 'none'; style-src 'unsafe-inline'">
<title>Telegram 旅遊搬移報告</title>
<style>
body{font:15px system-ui,sans-serif;margin:2em;color:#182331}
table{border-collapse:collapse;width:100%}td,th{border:1px solid #d5dde4;padding:.55em;vertical-align:top}
th{background:#eff4f7}td{white-space:pre-wrap;overflow-wrap:anywhere}
</style></head><body><h1>Telegram 旅遊搬移報告</h1><dl>""")
        for key, value in totals.items():
            out.write(f"<dt>{html.escape(key)}</dt><dd>{html.escape(cell(value))}</dd>")
        out.write("</dl><table><thead><tr>" + "".join(f"<th>{name}</th>" for name in COLUMNS) + "</tr></thead><tbody>")
        for row in rows:
            out.write("<tr>" + "".join(f"<td>{html.escape(cell(row[key]))}</td>" for key in COLUMNS) + "</tr>")
        out.write("</tbody></table></body></html>")
    return totals


def write_dry_run(folder, plan):
    with (folder / "dry-run.json").open("w", encoding="utf-8") as output:
        json.dump(plan, output, ensure_ascii=False, indent=2)
    columns = ("來源 ID", "狀態", "原因")
    with (folder / "dry-run.csv").open("w", encoding="utf-8-sig", newline="") as output:
        writer = csv.writer(output)
        writer.writerow(columns)
        writer.writerows([csv_cell(item[key]) for key in columns] for item in plan["明細"])
    with (folder / "dry-run.html").open("w", encoding="utf-8") as output:
        output.write('<!doctype html><html lang="zh-Hant"><meta charset="utf-8">')
        output.write('''<meta http-equiv="Content-Security-Policy" content="default-src 'none'">''')
        output.write('<title>Telegram Dry Run</title><h1>Dry Run 預覽</h1><dl>')
        for key, value in plan.items():
            if key != "明細":
                output.write(f"<dt>{html.escape(key)}</dt><dd>{html.escape(cell(value))}</dd>")
        output.write("</dl><h2>限制與處理明細</h2><ul>")
        for item in plan["明細"]:
            output.write("<li>" + "｜".join(html.escape(cell(item[key])) for key in columns) + "</li>")
        output.write("</ul></html>")


def write_operation_report(folder, stem, stats, rows):
    columns = list(dict.fromkeys(key for row in rows for key in row))
    with (folder / f"{stem}.json").open("w", encoding="utf-8") as output:
        json.dump({"統計": stats, "明細": rows}, output, ensure_ascii=False, indent=2)
    with (folder / f"{stem}.csv").open("w", encoding="utf-8-sig", newline="") as output:
        writer = csv.writer(output)
        writer.writerows((("統計", "數量"), *((key, csv_cell(value)) for key, value in stats.items()), ()))
        writer.writerow(columns)
        writer.writerows([csv_cell(row.get(key)) for key in columns] for row in rows)
    with (folder / f"{stem}.html").open("w", encoding="utf-8") as output:
        output.write("""<!doctype html><html lang="zh-Hant"><meta charset="utf-8">
<meta http-equiv="Content-Security-Policy" content="default-src 'none'"><title>Telegram 重新分類</title>
<h1>Telegram 重新分類</h1><dl>""")
        for key, value in stats.items():
            output.write(f"<dt>{html.escape(key)}</dt><dd>{html.escape(cell(value))}</dd>")
        output.write("</dl><table border='1'><thead><tr>")
        output.write("".join(f"<th>{html.escape(key)}</th>" for key in columns))
        output.write("</tr></thead><tbody>")
        for row in rows:
            output.write("<tr>" + "".join(
                f"<td>{html.escape(cell(row.get(key)))}</td>" for key in columns
            ) + "</tr>")
        output.write("</tbody></table></html>")


def attachment_name(msg):
    suffix = Path(msg.media.get("name") or "").suffix or mimetypes.guess_extension(msg.media.get("mime", "")) or ""
    if msg.media["kind"] == "photo":
        suffix = ".jpg"
    if not re.fullmatch(r"\.[a-zA-Z0-9]{1,12}", suffix):
        suffix = ".bin"
    return f"{msg.id}{suffix}"


def attachment_record(msg, partial: Path, hash_file=True):
    size = partial.stat().st_size
    expected = msg.media.get("size")
    if expected is not None and size != expected:
        return {"來源 ID": msg.id, "狀態": "附件大小不符", "實際大小": size, "預期大小": expected}
    name = attachment_name(msg)
    target = partial.with_name(name)
    result = {"來源 ID": msg.id, "狀態": "已備份", "檔案": f"media/{name}", "大小": size}
    if hash_file:
        with partial.open("rb") as handle:
            result["SHA-256"] = hashlib.file_digest(handle, "sha256").hexdigest()
    try:
        if os.name == "nt":
            # Windows rename fails if the destination already exists.
            partial.rename(target)
        else:
            os.link(partial, target)
    except FileExistsError:
        return {"來源 ID": msg.id, "狀態": "已有同名檔案，保留現有檔案供人工核對"}
    return result
