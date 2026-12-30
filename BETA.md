# WhatsApp Vault 2.1 for Windows

Quit Vault from the system tray before switching versions. Install 2.1 or extract the complete ZIP to a fresh folder and open WhatsAppVault.exe. Use Apple Devices for iPhone USB support. Closing the window leaves Vault running in the tray.

**Your 2.0 profile stays in place** under %LOCALAPPDATA%\WhatsAppVault-Beta2. Existing chats, credentials, backups, automatic mode and paired folder are reused. Ordinary folder sync starts on launch. Check the paired path before connecting a new phone.

- **Chats** opens your local, searchable history.
- **Backup → Back Up Now** requests incremental messages and media. **Backup options** includes manual messages-only backup. **Turn on automatic backup** is a separate, one-time choice.
- **Storage** shows your saved folder, working copy, sync progress and AI-readable chats. **Check disk space** is read-only.
- **Settings** holds privacy, archive preferences, import details, exports and offline transcription.

For external-drive setup, cleanup, direct OneDrive uploads or recovery across two vaults, keep using [version 2.0.10](https://github.com/dksherizen/whatsapp-vault-windows/releases/tag/v2.0.10) and its [guide](https://github.com/dksherizen/whatsapp-vault-windows/blob/v2.0.10/BETA.md). Version 2.1 recognizes already configured drives and waits when one is disconnected. Profiles configured for direct OneDrive uploads keep their settings and folder sync stays paused in 2.1. Normal folder sync works with OneDrive, Google Drive or another local sync folder.

## Listen to a voice note

Select **Play voice** in Chats. Vault decodes supported Ogg/Opus notes locally in memory and shows elapsed time and duration. **Stop**, switching chats or hiding the window ends playback. **Save original** exports the unchanged file. Previews are limited to 30 minutes.

## Backup space

On Backup, check **USB backup** for the incoming files and **Imported chats and media** for the local working copy. The buttons open the USB backups directory and the vault. The bundled reader counts GB saved as each retained file finishes. The figure excludes skipped files and existing backup contents. An approximation mark indicates a fallback estimate. Free space is measured on the backup drive. Importing media and building the archive can use additional space. One GB is one billion bytes.

## Follow a backup from any tab

Watch the progress lines above Chats, Backup and Storage. The iPhone and folder can work at the same time. Each line shows its current step and elapsed time. After measurable progress, Vault estimates the time left in that step. The phone may give no total while comparing files or waiting for confirmation. A transfer step reaching 100% can still be followed by import, archive updates and folder sync.

Wait for import completion and, if paired, a completed folder pass on this PC. Pending work or an interrupted sync needs attention. The cloud provider reports when files reach its servers.

## Backup and import

Wait for any running import to finish before switching versions. Quit the prior beta from its tray menu. Extract the new ZIP to a new folder. Do not move or replace the local profile. A paired profile resumes automatic sync on launch.

- **USB progress** shows the current step. A transfer step at 100% can still be followed by iPhone confirmation, verification and import. During steps without a reliable total, Vault shows the activity instead of an estimate.
- **Back Up Now** imports automatically and uses your saved privacy and sync settings. When Vault recognizes an encrypted iPhone backup, it asks for the password before transfer. Enter your backup password and press **Enter**.
- **Backup saved** means the transfer is on this PC. If Vault first detects encryption after the transfer or needs a corrected password, enter it and press **Enter** to finish the same import. You can disconnect the iPhone.
- **Remember password on this PC** saves a verified password for one iPhone in Windows Credential Manager after a successful encrypted import. Leave the password field blank on future USB backups for that iPhone. **Automatic backup on USB connection** stays off unless you enable it. Use **Backup options → Forget password** to remove the saved password.
- **Import from a saved backup or CSV** lists completed transfers from this profile. The list refreshes when a transfer ends. Choose a saved entry and **Import all without USB**. For a chat-selection backup, use Preview and choose chats. An incomplete transfer stays unavailable.
- **Import complete** shows message and media counts. Unmatched attachment references are counted separately. More than one reference can point to the same file. Choose **Open Chats** to inspect your history.
- **Copy full log** copies all recorded events, even when you scroll up. **Jump to latest** resumes following new entries. **Save log** writes a new local text file. Save before quitting or starting a new job. Treat logs as private.

## Storage and sync

**Working copy on this PC** shows the local profile folder and total counts. Use **Open working copy** to find vault.db and the media folder. Keep them together on this PC. The separate outgoing selection shows what may be sent. **Privacy settings** opens the privacy controls.

1. Choose **Choose folder**, pick a private synced folder, review the destination and counts, then select **Save and continue**. Sync starts immediately. **Change location** leaves previous files intact. Existing 2.0 pairings automatically create readable files under `Chats/PC-…` during sync. **Open AI-readable chats** opens this PC’s index and monthly files. For the last 14 days use `recent/YYYY-MM-DD.csv`. For history start with `chats_index.csv`, then use just the relevant chat and month. Pages are regenerated from this PC’s outgoing selection. Do not edit generated files. The folder is unencrypted.
2. Watch the current step on **Storage**. Percentages and remaining counts apply to that step. Elapsed time covers the whole folder check. Originals are verified before messages are published. A large first transfer can take time.
3. **Folder check complete on this PC** means Vault finished the local exchange. **Last changes on this PC** lists message and media counts separately from AI archive files written to the folder. A text-only transfer can create thousands of readable files. These counts describe the last change, even after later checks with no changes. They do not measure cloud upload progress.
4. Check **Google Drive for desktop → Sync activity** in the Windows taskbar to verify that uploads have finished. Vault cannot see Google’s upload queue. On a second PC, let Drive finish downloading, then check a few chats and attachments.

## Reading the shared folder

Each PC writes its own `status/PC-<id>.json` last, even when no chats changed. Use the relative `archive_path` in the status record. **Settings → Archive name and time zone** controls the friendly PC name and the time zone for the daily files. The default name comes from Windows. The name, timestamps and totals are readable by anyone with folder access.

| Field | Meaning |
| --- | --- |
| `last_phone_import_at` | Most recent successful USB backup import on this PC, including imports of saved Vault USB transfers. A new import may contain older messages. A null value means no successful USB import is recorded here. |
| `last_sync_at`, `last_successful_sync_at` | Latest completed folder pass and latest pass without pending work, in UTC. The provider can still be uploading. |
| `newest_message_at`, `total_chats`, `total_messages`, `sync_scope` | Only the selected outgoing archive. Other PCs may have different selections. |
| `pending_bundles`, `deferred_messages`, `sync_state` | Incoming bundles awaiting files, outgoing messages awaiting originals and local completion state. |
| `recent` | Daily CSV paths relative to the archive, SHA-256 hashes and row counts. Use these directly for recent questions. |
| `index_sha256` | SHA-256 of the exact bytes of `index.json`. Its `updated_at` reflects content changes. |

In `index.json`, `months` describes all-chat CSVs and each chat's `monthly_checksums` describes its own CSVs. Check `sha256` on the downloaded bytes and `row_count` on parsed records after the header. Treat missing files, mismatches and partial syncs as incomplete. Check again after the provider catches up. Hashes detect inconsistent delivery. Anyone with write access could change the files and hashes together.

The daily window advances at the next folder check after local midnight. The first 2.0.4 refresh regenerates readable files and can take longer. Vault updates unmodified copies of `CLAUDE.md` and `AGENTS.md` and keeps user edits. Existing month and chat filenames stay the same. The original UTC fields and raw message text are preserved. `system_event` describes recognized timer and group events. A member identifier without a reliable action code does not prove someone left. `ios_message_type` preserves the original numeric `ZMESSAGETYPE` code, including zero. Older rows can recover it on a subsequent phone import if still available. Blank means unknown. For empty messages without a saved original, `message_type` distinguishes an unsaved attachment from unsupported content. ZIP backups retain the portable v1 schema.

## Older CSV import

Open **Backup → Import from a saved backup or CSV → Preview older CSV** and choose a UTF-8 or UTF-16 CSV with columns `datetime`, `chat`, `sender`, `message` and `in reply to` in that order. The date is New York local time, even if your readable archive uses another time zone. Use ISO dates such as `2025-01-02 13:15` or US month/day/year. `Me` indicates outgoing messages. Existing messages are matched by normalized chat title, minute, direction and text, ignoring case and extra whitespace. With no message IDs, identical messages in a minute can be indistinguishable.

Vault removes a leading `[media]`, `[photo]`, `[video]`, `[document]` or `[no text]` for matching. It checks captions first, then pairs bare placeholders one to one with attachment or empty rows in the same chat, minute and direction. The preview counts matched attachments and skips uncertain placeholders. Earlier duplicates remain in place.

The preview counts matches, repeated rows, skipped rows and new messages. A chat name that matches several conversations or an uncertain daylight-saving time is skipped unless an existing message resolves the time. Unrecognized chat titles create separate conversations. Confirm to add the new rows tagged `legacy_csv` and use the saved sharing settings. Existing messages and attachments are preserved. A changed file or selection requires another preview.

## Automatic sync

Quit the older beta from its tray menu, extract this ZIP to a new directory and open WhatsAppVault.exe on each PC. Existing beta profiles reuse their saved folder and outgoing selection. If you need to change those before the next automatic pass, do that in the earlier beta first.

On **Backup**, choose **Turn on automatic backup** or **Backup options → Automate messages only** once. Earlier automatic Quick Backup users stay on **Messages only** until they switch. If Vault already has the saved password, you can change modes before connecting the phone. Otherwise detect the iPhone and enter its backup password. Keep Vault running in the tray and unlock the iPhone if requested. A single transfer imports all chats and updates the paired folder for your saved selection.

**Messages + media** uses the last completed Media Backup for this phone, even if a Quick Backup ran more recently. The first media transfer can be large. The iPhone decides how much to send. If a previous media index is unusable, Vault tries an incremental messages-only backup and shows a recovery notice. If neither index can be used, Vault stops before requesting another full transfer. Use **Back Up Now** with media once to recover. **Pause automatic backup** stops future automatic starts. Windows can show one reminder per day after the last successful USB import becomes more than 24 hours old. Expired messages may already be gone by then.

A paired Vault receives and sends changes on launch, on connection, after imports and every five minutes while running, including when hidden in the tray. Quitting stops checks. Keep your desktop cloud client running. **Folder check complete on this PC** records a local pass. Your provider may still be transferring files. Use **Sync now** for an immediate pass. Delayed files and unavailable folders are retried. Check Storage for conflicts. Save or reload privacy edits to resume periodic checks. Imports use saved settings.

Starting in 2.1.1, when at least 32 distinct originals are queued, Vault sends messages without originals first. It saves progress in standard bundles of up to 256 originals and their messages. After interruption it can recheck the unfinished batch. Missing originals keep their messages queued. Readable pages and status update after the folder pass. Cloud delivery order can vary.

For automatic updates, Vault uses private verification records for unchanged monthly pages in its own shared archive. It checks the destination, date, size and file timestamps. Damage that preserves that metadata may go unnoticed until the next day’s check or **Sync now**, which verifies the generated pages against their expected hashes. This does not verify remote cloud storage or every original.

The outgoing selection limits what this PC sends. A receiving PC can read everything in the shared folder. Deletions are not mirrored. Keep this unencrypted folder private and retain separate backups.

## Import from previous Vault

On the original computer, open **Backup → Import from previous Vault** in an empty local profile. Wait for any previous backup to finish. The button copies the earlier Windows profile on this computer, including saved originals. It does not contact the phone. It reads a snapshot of the earlier database and verifies the originals. It leaves the original files and previous cloud settings alone.

The import is one-time. A later backup made in the older application does not flow into 2.1. Use Storage to check the outgoing selection before connecting a new cloud folder. Existing generated CSV archives are separate and are unsuitable for pairing. If a transfer is interrupted, identical copied originals can be reused on retry. The import refuses an occupied or paired destination.

On a second PC, use **Storage → Choose folder** and the same already-populated folder. The first sync starts automatically. The other PC does not need another import from the old app or the phone. When setting up Vault on a shared computer, remember the vault is a full readable copy available to that Windows user.

## Use only disposable test data

1. Leave your regular Vault, phone backups and existing cloud folders alone. Use synthetic copies for evaluation.
2. On Backup, expand Import from a saved backup or CSV. Choose a test backup folder and preview it before importing.
3. In Settings, choose the outgoing chats under Privacy. This also scopes the local AI index. Leave the folder unpaired unless testing sync.
4. On the first test PC, choose a new empty folder inside a synced drive. On other test PCs, wait for Vault2-beta.id to arrive from the first PC. Only connect once the marker is visible. Keep the contents available offline.
5. Wait for automatic checks or click Sync now on the writers and then the readers. Recheck after the cloud client finishes. All incoming chats in this folder can be read. Sharing is unencrypted. Removing a chat from your selection or disconnecting does not retract past copies.
6. Review deferred messages, incoming bundles and differences. Incoming conflicting text is held separately. The main chat keeps its previous version. There is no automatic conflict resolution.
7. AI access offers a local index and optional standalone folders with or without original files. The live index can link to adjacent local originals. Give a reader just a messages-only export if it should not receive the originals. Archive pages use UTC. Windows displays local time.
8. Keep an independent versioned backup. This release has not been qualified across two physical PCs.

## For developers

The separate source ZIP includes build-windows.ps1, tests and isolated checks. Use the Windows build script for the native executable. The source ZIP excludes the release workflow. The per-user installer keeps the 1.x installation separate. The checks folder contains beta_matrix.py for the large simulation and independent_pcs.py for the multi-process test. Run them as modules with no arguments for local disposable tests. A supplied directory must be new and is retained. No personal vault or cloud account is required.
