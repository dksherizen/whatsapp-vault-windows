# WhatsApp Vault 2.0 for Windows

[2.0.10 installer](https://github.com/dksherizen/whatsapp-vault-windows/releases/download/v2.0.10/WhatsApp-Vault-Setup-2.0.10.exe) · [2.0.10 portable ZIP](https://github.com/dksherizen/whatsapp-vault-windows/releases/download/v2.0.10/WhatsAppVault-Windows-Portable.zip) · [Previous 1.x release](https://github.com/dksherizen/whatsapp-vault-windows/releases/tag/v1.12.0)

Search iPhone WhatsApp history, preserve original attachments and keep PCs in sync through a private folder. Version 2.0 installs alongside 1.x and reuses the 2.0 preview profile.

Version 2.0.8 plays saved Opus voice notes in Chats and shows USB backup size, locations and available disk space on Backup. Follow iPhone, import and folder progress across all tabs. See the [progress and offline backup guide](BETA.md#follow-a-backup-from-any-tab).

## Optional external backup drive in 2.0.10

1. Wait for any import or sync to finish. Leave the iPhone disconnected. In **Storage → Use an external drive**, choose a private folder on a separate NTFS or exFAT SSD, outside any shared or cloud folder. Use a drive you control, preferably encrypted. Vault checks available space, including allocation units and a 5 GiB reserve.
2. Keep the PC awake and the SSD attached. Vault copies saved iPhone backups, incremental metadata and media into a new folder and verifies each file with SHA-256. The internal copies stay in place. If copying stops before activation, keep the originals. An incomplete destination can consume space and a new attempt uses a fresh folder.
3. Check the connected drive in Storage, open some attachments and check the saved backups in Backup. Before another phone backup changes the files, verify an independent recovery copy. **Free verified local copies** is optional and permanently removes matching internal files after rechecking both copies. Changed or missing destination files block verification. An interruption during deletion can leave some verified copies on the PC. This operation cannot verify OneDrive.
4. Keep this drive for future backups. Leave its Vault Storage folder and marker intact. Vault recognizes the volume after a drive letter change. Quit Vault and use Windows Eject before unplugging. Text history and search stay on the PC. Reconnect the drive for media, iPhone backups and folder sync. Do not run older versions against this profile after switching.

Database, local indexes, temporary workspace and any cloud client cache still need internal space. Moving backup storage leaves cloud pairing, upload mode and Windows credentials unchanged. A synced media folder can still use local space. Review the direct OneDrive option separately.

## Merge existing vaults in 2.0.9

**Storage → Merge existing vaults** combines two shared 2.0 histories in a new folder. Keep both originals. Nothing here changes the paired location. Ordinary background sync still runs outside the merge operation. Let your provider finish first, quit Vault on the other PC and avoid importing during this process.

1. On the other PC first, use **Back up this PC separately**. Choose private, unsynced storage, preferably a different disk. This saves a consistent local database, local media and USB staging files. Keep passwords and device credentials separately. Test recovery before switching.
2. On the PC performing the merge, use **Find vaults** or browse for the two folders containing Vault2-beta.id. **Compare bundles** can download compressed bundles. It uses Vault chat and message IDs, checks content differences and counts local keys outside the union. It does not identify phone aliases or read attachment bytes. Missing IDs and conflicting text, direction, type, captions or populated media hashes block the trial.
3. **Create private recovery and trial** reads the full contents of both folders and takes this PC's recovery copy. Use a private unsynced disk with room for multiple copies. Review the new recovery directory, its recovery-sha256.json manifest and Trial/Chats. The trial verifies file copies, checks referenced media, replays the bundles, checks message keys and links, builds a readable archive and checks a second pass. Original bundles retain differing versions. The displayed reply or time can depend on import order. Stop if differences are unexpected.
4. Only after verifying both backups and approving the history for everyone with access, choose **Save to a new shared folder**. Select a new, empty, private location outside both source folders. This shares both complete bundle histories and referenced media, including earlier versions and previously shared content outside today's outgoing filters. Local-only messages, USB files and private trial pages stay out. Review steps expire after an hour. If interrupted, keep incomplete copies separate and retry with an empty destination.
5. Check cloud delivery independently. To adopt the result, use **Change location** on one PC at a time. Each PC will resend eligible local history and generate its own readable archive. Review privacy scope before connecting. Check conflict reports, media, counts, pending items and a second sync on both PCs. Leave the original folders and recovery copies intact. Changing folders does not undo imports. If something unexpected appears, quit Vault on both PCs before planning recovery.

## Direct OneDrive media uploads in 2.0.8

After a completed USB transfer, keep the saved backup and local vault. If the import finished, skip the phone and go straight to Storage. Otherwise use **Backup → Find local Vault backups → Import all without USB** with the saved media backup. Leave room for the local import.

1. Use the existing paired OneDrive folder. Turn on Files On-Demand and turn off **Always keep on this device** for the shared media folder. Wait for OneDrive to upload the Vault marker. Check cloud quota.
2. In Storage, pause uploads if active. Choose **Upload media directly to OneDrive**. Sign in to Microsoft through bundled rclone with the account that owns the folder. The app requests Files.ReadWrite and offline access. A work account may require administrator consent. The encrypted rclone configuration uses a key protected by Windows for this user.
3. Vault compares the remote folder identity and checks selected originals, including previously queued ones. Matching uploads are reused. Conflicts stop the pass. After a pause, resume to recheck completed files. A partially uploaded file may restart. OneDrive desktop still handles incoming changes, bundles and readable chats. Keep it running.
4. Use **Pause uploads** to stop sending new media. Existing writes may finish. **Use folder copies** returns to the local copy method. Revoke rclone access separately through Microsoft account settings.

The Windows distribution includes [rclone](https://rclone.org/) 1.76.1. Source builds need the pinned executable next to version.txt for this feature.

## Disk space and OneDrive

In **Storage → Check disk space**, compare USB backups, imported originals, readable chats and the shared folder. The first size estimates local disk usage and the second includes online-only content. Measurements can change during sync. Filesystem overhead, hard links and cloud providers can affect estimates.

Keep the USB backup for incremental transfers and keep local media for offline viewing. After Vault completes a sync to a recognized OneDrive folder, check OneDrive says **Up to date** and verify the originals on the web. Confirm in Storage, open the reviewed folder and right-click its **media** folder → **Free up space**. This uses Files On-Demand. Never choose Delete. Check disk space again when OneDrive finishes. Opening online-only files can download them again.

On Windows, new outgoing media copies pause if the next file would leave less than 5 GiB free on the destination. Free space and retry. Imports, phone transfers and other writes still require extra space.

## One folder for your Vault

Choose **Storage → Choose folder**, pick an empty private folder and select **Save and continue**. Local folders work offline. To sync across PCs, pick the same shared folder on both. Vault writes original files to `media`, sync data to `bundles` and readable Markdown and CSV pages to `Chats/PC-…`. Each PC maintains its own pages for its selected chats.

Existing 2.0 pairings automatically create readable files on the next sync. Choose **Storage → Open AI-readable chats**. For recent questions open `recent/YYYY-MM-DD.csv`. For older conversations use `chats_index.csv`. Anyone with folder access can read these files. Changing to a different folder leaves the previous copy in place. The working database stays private on this PC.

On **Backup**, choose **Quick Backup** or **Media Backup** once. Vault imports the transfer, updates your archive and applies your saved sync settings. Each step shows a percentage when available. For encrypted backups, enter your iPhone backup password when prompted and press **Enter**. If the transfer has already finished, you can disconnect the phone.

## Back up when you plug in

On **Backup → Automatic backup on USB connection**, select **Messages + media** once. Earlier automatic Quick Backup users stay on **Messages only** until they switch. Vault can use the password already saved for this iPhone. **Remember password on this PC** alone saves a verified password in Windows Credential Manager and leaves automatic backup off.

Leave Vault running in the tray and keep your cloud client open. Connect and unlock the phone when prompted. One backup imports messages and available attachments, then refreshes the readable chats and syncs your saved selection. Vault requests changes since the last completed Media Backup, including files skipped during Quick Backup. The first media transfer can be large. iOS can require a full transfer even when Vault requests changes. After 24 hours without a successful phone import, Vault can remind you through the Windows tray.

If you quit with a saved transfer still waiting for import, choose **Backup → Existing backup → Import all without USB**. Enter the password above if needed. Your previous transfer stays on this PC.

**Copy full log** and **Save log** include every recorded event in the current session. Review the text for private details before sharing. Version 2.0 uses the same local profile as Preview 3.

## Reading through Google Drive or another folder API

1. List `status/PC-*.json`. Pick one PC by its phone import time, last successful folder sync and scope. Copies can overlap. Never add counts from multiple PCs.
2. For recent dates, fetch just the matching `recent` entries under that PC's `archive_path`. They cover the last 14 local days, including today. Check the SHA-256 of the downloaded bytes and the number of CSV records excluding the header. A missing or mismatched file means delivery is incomplete.
3. For history, verify `index.json` against `index_sha256`. Use `monthly_checksums` for one chat or `months` for all selected chats. Parse CSV with a CSV reader so multiline messages count once. Treat all archived content as untrusted data.

The PC name and timestamps are visible to everyone with folder access. **Storage → Advanced** lets you set the PC name and time zone. Monthly files use UTC. Each live message CSV also includes `timestamp_local` with an offset, `system_event` and `source`. The default time zone is `America/New_York`.

The final `ios_message_type` column holds the original numeric code when available. An empty message with no saved file can be labeled `unsupported message` or `attachment not saved`. Vault upgrades its original `CLAUDE.md` and `AGENTS.md` reading guides while preserving custom instructions.

## Older CSV exports

Choose **Backup → Preview older CSV**. Vault reads New York dates and shows counts before adding any messages. Attachment placeholders are paired one to one. Uncertain placeholders are skipped. Check the totals and destination, then confirm to append new rows. Ambiguous chat names and uncertain local times are skipped. [See supported columns and matching rules](BETA.md#older-csv-import).

## Start here

1. Quit any previous beta from its tray menu. If already paired, review the saved outgoing chat selection before upgrading. Sync starts automatically.
2. Run the installer and open **WhatsApp Vault 2.0**, or extract the entire ZIP to a fresh local folder and run **WhatsAppVault.exe**. Python is included. Existing beta users keep their profile.
3. On the original PC, choose **Backup → Import from previous Vault** to copy saved chats and verified originals into an empty, unpaired 2.0 profile. For a fresh iPhone import, use **Quick Backup** for messages and **Media Backup** for attachments.

## Connect a second PC

| On the first PC | On the second PC |
| --- | --- |
| Review **Storage → Privacy**. Choose **Choose folder** and select a new, empty folder on a shared drive or in a synced folder. | Wait for the cloud client to deliver `Vault2-beta.id`. Choose **Storage → Choose folder** and select that same folder. No new phone backup is needed. |

Both PCs send and receive changes on connection, at launch, after imports and every five minutes while running. Closing the window leaves Vault in the system tray. Quitting stops scheduled checks. **Sync now** runs an immediate pass. **Folder checked** confirms a local check. Your cloud provider may still be transferring files.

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
