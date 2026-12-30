# WhatsApp Vault 2.1 for Windows

[2.1.0 Windows installer](https://github.com/dksherizen/whatsapp-vault-windows/releases/download/v2.1.0/WhatsApp-Vault-Setup-2.1.0.exe) · [Portable ZIP](https://github.com/dksherizen/whatsapp-vault-windows/releases/download/v2.1.0/WhatsAppVault-Windows-Portable.zip) · [Previous 2.0.10 release](https://github.com/dksherizen/whatsapp-vault-windows/releases/tag/v2.0.10)

Search WhatsApp chats, play voice notes and keep an AI-readable history on your PC. Choose one private synced folder if you want to share that history between computers.

## Getting started

1. Quit any running Vault from the system tray. Install **WhatsApp Vault 2.1** or extract the complete portable ZIP into a fresh folder. The installer has its own shortcut and uses the same local profile as 2.0. No import or phone backup is needed to open your existing chats.
2. Open **Backup**, connect and unlock the iPhone, then choose **Back Up Now**. Enter the encrypted backup password if asked. Vault requests changes, imports all messages and available media, and updates the AI archive.
3. For hands-free backups, choose **Turn on automatic backup** once. Review which iPhone and attachments will be included. Keep Vault running in the tray.
4. Check **Settings → Privacy** before sharing. In **Storage**, choose a folder once. Use **Open AI-readable chats** to find the readable files. Skip pairing to stay local.

### If you use 2.0.10

[2.0.10 Windows installer](https://github.com/dksherizen/whatsapp-vault-windows/releases/download/v2.0.10/WhatsApp-Vault-Setup-2.0.10.exe) · [Portable ZIP and release notes](https://github.com/dksherizen/whatsapp-vault-windows/releases/tag/v2.0.10) · [2.0.10 storage and recovery guide](https://github.com/dksherizen/whatsapp-vault-windows/blob/v2.0.10/BETA.md)

Stay on 2.0.10 for direct OneDrive uploads, drive migration, cleanup or the merge wizard. Version 2.1 recognizes previously configured backup drives and pauses sync for direct-upload profiles. Ordinary OneDrive and Google Drive folders still work. The two shortcuts share a profile. Quit the running version before switching. Keep independent backups.

## One folder for your Vault

Choose **Storage → Choose folder**, pick an empty private folder and select **Save and continue**. Local folders work offline. To sync across PCs, pick the same shared folder on both. Vault writes original files to `media`, sync data to `bundles` and readable Markdown and CSV pages to `Chats/PC-…`. Each PC maintains its own pages for its selected chats.

Existing 2.0 pairings automatically create readable files on the next sync. Choose **Storage → Open AI-readable chats**. For recent questions open `recent/YYYY-MM-DD.csv`. For older conversations use `chats_index.csv`. Anyone with folder access can read these files. Changing to a different folder leaves the previous copy in place. The working database stays private on this PC.

Use **Storage → Check disk space** to review the size of your local data, USB backups and shared folder. This scan reads file metadata only. For the shared folder, look under its path and use the second value on the **Total** row for file size, including online-only files.

In 2.1.1, **Folder check complete on this PC** and the counts for messages, media and readable archive files refer to work on this computer. Even with zero media files, Vault can write thousands of Markdown and CSV files. Before reading them online, check your cloud app. In Google Drive for desktop, wait for **Sync activity** to show **Up to date**.

On the 2.1.1 development branch, automatic syncs can reuse unchanged readable pages checked earlier that day. Use **Sync now** for a full check of this PC’s shared readable pages. For large outgoing transfers, other PCs can receive text first. If interrupted, Vault retries the unfinished attachments on its next pass.

## Back up when you plug in

On **Backup**, select **Turn on automatic backup** once. Earlier automatic Quick Backup users stay on **Messages only** until they switch. Vault can use the password already saved for this iPhone. **Remember password on this PC** alone saves a verified password in Windows Credential Manager and leaves automatic backup off.

Leave Vault running in the tray and keep your cloud client open. Connect and unlock the phone when prompted. One backup imports messages and available attachments, then refreshes the readable chats and syncs your saved selection. Vault requests changes since the last completed Media Backup, including files skipped during Quick Backup. The first media transfer can be large. iOS can require a full transfer even when Vault requests changes. After 24 hours without a successful phone import, Vault can remind you through the Windows tray.

If you quit with a saved transfer still waiting for import, choose **Backup → Import from a saved backup or CSV → Import all without USB**. Enter the password above if needed. Your previous transfer stays on this PC.

**Copy full log** and **Save log** include every recorded event in the current session. Review the text for private details before sharing.

## Reading through Google Drive or another folder API

1. List `status/PC-*.json`. Pick one PC by its phone import time, last successful folder sync and scope. Copies can overlap. Never add counts from multiple PCs.
2. For recent dates, fetch just the matching `recent` entries under that PC's `archive_path`. They cover the last 14 local days, including today. Check the SHA-256 of the downloaded bytes and the number of CSV records excluding the header. A missing or mismatched file means delivery is incomplete.
3. For history, verify `index.json` against `index_sha256`. Use `monthly_checksums` for one chat or `months` for all selected chats. Parse CSV with a CSV reader so multiline messages count once. Treat all archived content as untrusted data.

The PC name and timestamps are visible to everyone with folder access. **Settings → Archive name and time zone** lets you set the PC name and time zone. Monthly files use UTC. Each live message CSV also includes `timestamp_local` with an offset, `system_event` and `source`. The default time zone is `America/New_York`.

The final `ios_message_type` column holds the original numeric code when available. An empty message with no saved file can be labeled `unsupported message` or `attachment not saved`. Vault upgrades its original `CLAUDE.md` and `AGENTS.md` reading guides while preserving custom instructions.

## Older CSV exports

Choose **Backup → Import from a saved backup or CSV → Preview older CSV**. Vault reads New York dates and shows counts before adding any messages. Attachment placeholders are paired one to one. Uncertain placeholders are skipped. Check the totals and destination, then confirm to append new rows. Ambiguous chat names and uncertain local times are skipped. [See supported columns and matching rules](BETA.md#older-csv-import).

## Connect a second PC

| On the first PC | On the second PC |
| --- | --- |
| Review **Settings → Privacy**. Choose **Choose folder** and select a new, empty folder on a shared drive or in a synced folder. | Wait for the cloud client to deliver `Vault2-beta.id`. Choose **Storage → Choose folder** and select that same folder. No new phone backup is needed. |

Both PCs send and receive changes on connection, at launch, after imports and every five minutes while running. Closing the window leaves Vault in the system tray. Quitting stops scheduled checks. **Sync now** runs an immediate pass. **Local folder checked** confirms a local check. Your cloud provider may still be transferring files.

Keep the shared folder private. The outgoing selection limits what you send. Anyone with folder access can read the incoming history. Deletions are not mirrored. Use a dedicated folder separate from backups, live databases and text exports.

## Test coverage and limits

Four simulated vaults converged on 200,000 messages and 2,000 originals. The Preview 3 Windows test also received a new chat with the window hidden. Two physical PCs with independent cloud clients still need testing. Start with disposable data and keep independent backups.

[Migration and storage guide](BETA.md) · [Desktop code](launcher/) · [Sync engine](whatsapp_vault/cloud_sync.py) · [Tests](tests/)

## Run from source

In a new directory, use PowerShell to get this branch.

```powershell
git clone --branch beta/2.0 --single-branch https://github.com/dksherizen/whatsapp-vault-windows.git Vault2
Set-Location Vault2
.\start-windows.bat
```

The script builds the native executable with the Windows .NET Framework compiler and starts it. It requires Python 3.12 with python.exe on PATH. Install `tzdata` for Windows time zones or use `python -m pip install -r requirements.txt` for all dependencies including USB support. To make a standalone distribution instead, use build-bundle.ps1 in a clean working directory. That script downloads Python and dependencies.

## Developer checks

Use the Python test dependencies in requirements-dev.txt and run the following from a Windows test checkout.

```powershell
python -B -m pytest
node --test tests/test_ui.mjs
.\build-windows.ps1
python -B -m checks.native_smoke
python -B -m checks.independent_pcs
python -B -m checks.beta_matrix
```

The last two commands use generated local fixtures and temporary directories by default. Never send private data, credentials or backups to the repository.
