# WhatsApp Vault 2.0.10 for Windows

For a source checkout, install Python 3.12 and the packages in requirements.txt, then run start-windows.bat. For a portable build, extract the whole ZIP to a fresh local folder. Start WhatsAppVault.exe. The python and whatsapp_vault directories must remain alongside the program. The installer adds a separate WhatsApp Vault 2.0 shortcut. This build has no in-app release checks or installation options.

The separate local profile lives under %LOCALAPPDATA%\WhatsAppVault-Beta2. An empty list on first launch is expected. There is no automatic import of the installed vault. Closing hides the window. Use Quit Vault 2.0 in the tray to exit.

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

## Listen to a voice note

Select **Play voice** in Chats. Vault decodes supported Ogg/Opus notes locally in memory and shows elapsed time and duration. **Stop**, switching chats or hiding the window ends playback. **Save original** exports the unchanged file. Previews are limited to 30 minutes.

## Backup space

On Backup, check **USB backup** for the incoming files and **Imported chats and media** for the local working copy. The buttons open the USB backups directory and the vault. The bundled reader counts GB saved as each retained file finishes. The figure excludes skipped files and existing backup contents. An approximation mark indicates a fallback estimate. Free space is measured on the backup drive. Importing media and building the archive can use additional space. One GB is one billion bytes.

## Follow a backup from any tab

Watch the progress lines above Chats, Backup and Storage. The iPhone and folder can work at the same time. Each line shows its current step and elapsed time. After measurable progress, Vault estimates the time left in that step. The phone may give no total while comparing files or waiting for confirmation. A transfer step reaching 100% can still be followed by import, archive updates and folder sync.

Wait for import completion and, if paired, a completed folder pass on this PC. Pending work or an interrupted sync needs attention. The cloud provider reports when files reach its servers.

## Preserve a separate offline iPhone

With the owner's permission, use a fresh Windows account and leave its Vault local. Check Storage before import. A paired profile can share imported chats and media with everyone who has folder access. Keep the phone offline with Wi-Fi and cellular disabled. Avoid opening WhatsApp. With Apple Devices installed, connect over USB, unlock and trust the computer, and make an encrypted local device backup. Keep the password and preserve a separate copy of the completed backup before importing.

In Backup, choose the Apple backup folder containing Manifest.db, enter its password and use **Import all without USB**. Check the local chats and attachments before reconnecting. Only content present in the backup can be recovered. Expiration timers can run offline. Vault is a readable archive and does not restore WhatsApp on a phone.

## Backup and import

Wait for any running import to finish before switching versions. Quit the prior beta from its tray menu. Extract the new ZIP to a new folder. Do not move or replace the local profile. A paired profile resumes automatic sync on launch.

- **USB progress** shows the current step. A transfer step at 100% can still be followed by iPhone confirmation, verification and import. During steps without a reliable total, Vault shows the activity instead of an estimate.
- **Quick Backup** and **Media Backup** import automatically and use your saved privacy and sync settings. When Vault recognizes an encrypted iPhone backup, it asks for the password before transfer. Enter your backup password and press **Enter**.
- **Backup saved** means the transfer is on this PC. If Vault first detects encryption after the transfer or needs a corrected password, enter it and press **Enter** to finish the same import. You can disconnect the iPhone.
- **Remember password on this PC** saves a verified password for one iPhone in Windows Credential Manager after a successful encrypted import. Leave the password field blank on future USB backups for that iPhone. **Automatic backup on USB connection** stays off unless you enable it. Use **Forget password** there to remove the saved password.
- **Existing backup** lists completed transfers from this 2.0 profile. The list refreshes when a transfer ends. Choose a saved entry and **Import all without USB**. For a chat-selection backup, use Preview and choose chats. An incomplete transfer stays unavailable.
- **Import complete** shows message and media counts. Unmatched attachment references are counted separately. More than one reference can point to the same file. Choose **Open Chats** to inspect your history.
- **Copy full log** copies all recorded events, even when you scroll up. **Jump to latest** resumes following new entries. **Save log** writes a new local text file. Save before quitting or starting a new job. Treat logs as private.

## Storage and sync

**Advanced** shows the local profile folder and total counts. Use **Open working copy** to find vault.db and the media folder. Keep them together on this PC. The separate outgoing selection shows what may be sent. **Privacy settings** opens the privacy controls.

1. Choose **Choose folder**, pick a private synced folder, review the destination and counts, then select **Save and continue**. Sync starts immediately. **Change location** leaves previous files intact. Existing 2.0 pairings automatically create readable files under `Chats/PC-…` during sync. **Open AI-readable chats** opens this PC’s index and monthly files. For the last 14 days use `recent/YYYY-MM-DD.csv`. For history start with `chats_index.csv`, then use just the relevant chat and month. Pages are regenerated from this PC’s outgoing selection. Do not edit generated files. The folder is unencrypted.
2. Watch the current step on **Storage**. Percentages and remaining counts apply to that step. Elapsed time covers the whole folder check. Originals are verified before messages are published. A large first transfer can take time.
3. **Folder up to date** means Vault finished the local exchange. **Last successful folder sync** excludes failed and incomplete attempts. Later checks with no new messages keep the previous transfer summary.
4. Check **Google Drive for desktop → Sync activity** in the Windows taskbar to verify that uploads have finished. Vault cannot see Google’s upload queue. On a second PC, let Drive finish downloading, then check a few chats and attachments.

## Reading the shared folder

Each PC writes its own `status/PC-<id>.json` last, even when no chats changed. Use the relative `archive_path` in the status record. **Storage → Advanced** controls the friendly PC name and the time zone for the daily files. The default name comes from Windows. The name, timestamps and totals are readable by anyone with folder access.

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

Open **Backup → Preview older CSV** and choose a UTF-8 or UTF-16 CSV with columns `datetime`, `chat`, `sender`, `message` and `in reply to` in that order. The date is New York local time, even if your readable archive uses another time zone. Use ISO dates such as `2025-01-02 13:15` or US month/day/year. `Me` indicates outgoing messages. Existing messages are matched by normalized chat title, minute, direction and text, ignoring case and extra whitespace. With no message IDs, identical messages in a minute can be indistinguishable.

Vault removes a leading `[media]`, `[photo]`, `[video]`, `[document]` or `[no text]` for matching. It checks captions first, then pairs bare placeholders one to one with attachment or empty rows in the same chat, minute and direction. The preview counts matched attachments and skips uncertain placeholders. Earlier duplicates remain in place.

The preview counts matches, repeated rows, skipped rows and new messages. A chat name that matches several conversations or an uncertain daylight-saving time is skipped unless an existing message resolves the time. Unrecognized chat titles create separate conversations. Confirm to add the new rows tagged `legacy_csv` and use the saved sharing settings. Existing messages and attachments are preserved. A changed file or selection requires another preview.

## Automatic sync

Quit the older beta from its tray menu, extract this ZIP to a new directory and open WhatsAppVault.exe on each PC. Existing beta profiles reuse their saved folder and outgoing selection. If you need to change those before the next automatic pass, do that in the earlier beta first.

On **Backup → Automatic backup on USB connection**, choose **Messages + media** or **Messages only** once. Earlier automatic Quick Backup users stay on **Messages only** until they switch. If Vault already has the saved password, you can change modes before connecting the phone. Otherwise detect the iPhone and enter its backup password. Keep Vault running in the tray and unlock the iPhone if requested. A single transfer imports all chats and updates the paired folder for your saved selection.

**Messages + media** uses the last completed Media Backup for this phone, even if a Quick Backup ran more recently. The first media transfer can be large. The iPhone decides how much to send. If a previous media index is unusable, Vault tries an incremental messages-only backup and shows a recovery notice. If neither index can be used, Vault stops before requesting another full transfer. Use **Media Backup** once to recover. **Pause** stops future automatic starts. Windows can show one reminder per day after the last successful USB import becomes more than 24 hours old. Expired messages may already be gone by then.

A paired Vault receives and sends changes on launch, on connection, after imports and every five minutes while running, including when hidden in the tray. Quitting stops checks. Keep your desktop cloud client running. **Folder checked** records a local pass. Your provider may still be transferring files. Use **Sync now** for an immediate pass. Delayed files and unavailable folders are retried. Check Storage for conflicts. Save or reload privacy edits to resume periodic checks. Imports use saved settings.

The outgoing selection limits what this PC sends. A receiving PC can read everything in the shared folder. Deletions are not mirrored. Keep this unencrypted folder private and retain separate backups.

## Import from previous Vault

On the original computer, open **Backup → Import from previous Vault** in an empty local 2.0 profile. Wait for any previous backup to finish. The button copies the earlier Windows profile on this computer, including saved originals. It does not contact the phone. It reads a snapshot of the earlier database and verifies the originals. It leaves the original files and previous cloud settings alone.

The import is one-time. A later backup made in the older application does not flow into 2.0. Use Storage to check the outgoing selection before connecting a new cloud folder. Existing generated CSV archives are separate and are unsuitable for pairing. If a transfer is interrupted, identical copied originals can be reused on retry. The import refuses an occupied or paired destination.

On a second PC, use **Storage → Choose folder** and the same already-populated folder. The first sync starts automatically. The other PC does not need another import from the old app or the phone. When setting up Vault on a shared computer, remember the vault is a full readable copy available to that Windows user.

## Use only disposable test data

1. Leave your regular Vault, phone backups and existing cloud folders alone. Use synthetic copies for evaluation.
2. For a test iPhone backup folder, choose Backup, then Choose backup folder. Check the path and use Preview before deciding whether to merge. Quick Backup is messages first. Retrieving media is separate.
3. In Storage, choose the outgoing chats under Privacy. This also scopes the local AI index. Use Local only unless testing sync.
4. On the first test PC, choose a new empty folder inside a synced drive. On other test PCs, wait for Vault2-beta.id to arrive from the first PC. Only connect once the marker is visible. Keep the contents available offline.
5. Wait for automatic checks or click Sync now on the writers and then the readers. Recheck after the cloud client finishes. All incoming chats in this folder can be read. Sharing is unencrypted. Removing a chat from your selection or disconnecting does not retract past copies.
6. Review deferred messages, incoming bundles and differences. Incoming conflicting text is held separately. The main chat keeps its previous version. There is no automatic conflict resolution.
7. AI access offers a local index and optional standalone folders with or without original files. The live index can link to adjacent local originals. Give a reader just a messages-only export if it should not receive the originals. Archive pages use UTC. Windows displays local time.
8. Keep an independent versioned backup. This release has not been qualified across two physical PCs.

## For developers

The separate source ZIP includes build-windows.ps1, tests and isolated checks. Use the Windows build script for the native executable. The source ZIP excludes the release workflow. The per-user installer keeps the 1.x installation separate. The checks folder contains beta_matrix.py for the large simulation and independent_pcs.py for the multi-process test. Run them as modules with no arguments for local disposable tests. A supplied directory must be new and is retained. No personal vault or cloud account is required.