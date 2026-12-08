# Telegram Travel Migrator V1.1.1

[Traditional Chinese guide](README.md) · [Upgrade from V1.1](docs/UPGRADE-1.1.1.zh-TW.md) · [Acceptance checklist](docs/ACCEPTANCE.zh-TW.md)

A local PySide6 application that reads a private Telegram broadcast channel, organizes its travel messages, and copies them to a confirmed private Topics supergroup. It runs on Windows with Python 3.12 and Telethon. It keeps source activity read-only and preserves album batches and the server's original forwarding information whenever available.

## Install and use

1. Check the SHA-256 file, extract the Windows ZIP to a local writable folder, and run `install.bat`, then `start.bat`. Python and dependencies install into a standalone `.venv`.
2. Enter your Telegram application credentials locally. Sign in with a phone code or use **Settings → Devices → Link Desktop Device** on your iPhone to scan the QR code. An existing valid session can be reused. Sign-in diagnostics contain stage and error information with credential values excluded.
3. Select a private source channel and a private Topics supergroup. Refresh the chat list when you create or configure a group. Scan the available history or choose a Taipei-time date range. Repeat a scan to read only new history for that range, or choose a rescan. Review candidates, OCR, message counts, albums, and topic suggestions before copying.
4. Back up the inventory and original attachments to local storage or a Synology SMB share. Optional backup file SHA-256 checks and Telegram message field comparisons report separate results.
5. Complete a Dry Run and a successful copy-and-readback in an independent test channel and group. Select the distinct live pair, run its Dry Run, review the destination and counts, and confirm twice to start a live copy. Known failures are retryable, while uncertain sends are checked against the destination before changing their status.

## Reclassify existing copies

Select copied messages in the review tab and choose the reclassification action. A selected album member includes the entire album. Dry Run shows the recorded copies and the destination topic. After confirmation, the app forwards again from the original source and verifies the new copies before changing the primary mapping. It retains old copies by default. Removing the listed old copies requires fresh validation and a separate confirmation. History and a read-only destination audit are available without rescanning the source history.

## Optional local models

Run `install-ocr.bat` for CPU OCR or `install-ocr.bat cuda` for CUDA 13.0. Supply a compatible NVIDIA driver yourself. Traditional Chinese, Simplified Chinese, Japanese, Korean, and English use compatible EasyOCR model groups. Models are fetched on demand and private image data stays local.

For optional type classification, install `requirements-semantic.txt` in the app's venv and choose a trusted local multilingual Sentence Transformers safetensors directory. Conflicting geographic evidence remains visible for review. Rules run on their own, with no paid service or hosted processing requirement.

## Development

Run `acceptance.bat` for the local test suite and GUI check or `build-zip.bat` to build the Windows archive. Read the [verification report](docs/TEST-REPORT.zh-TW.md) for the environments and outcomes actually checked, and [third-party notices](docs/THIRD-PARTY.md) for dependencies and license details. This repository remains private.

## License

This project is licensed under the [MIT License](LICENSE). Third-party dependencies and models retain their respective licenses.
