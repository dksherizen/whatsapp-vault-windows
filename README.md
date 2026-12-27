# WhatsApp Vault

[Download the latest Windows installer](https://github.com/dksherizen/whatsapp-vault-windows/releases/latest)

### Updating Vault

Install version 1.10.2 or later once. Choose **Check for updates** in the sidebar. You can also turn on daily checks while the app is open. Vault contacts GitHub to find the latest stable release. It sends no chats, phone IDs or backup credentials with those requests.

Choose **Download update**. Vault checks the file size and SHA-256 digest against GitHub’s release metadata. Choose **Quit Vault and install** when ready, then follow Windows Setup and keep your existing folder. Wait for imports, backups and media jobs to finish first. Portable users can choose **View releases** and extract the new portable ZIP after quitting Vault from the tray.

For maintainers, increment the version in `version.txt`, the installer, the sidebar and the package fallback before publishing a new version on the public repository’s `main` branch. The updater ignores equal and older versions.

WhatsApp Vault keeps a searchable copy of your iPhone WhatsApp history on your computer. It uses Apple's local backup protocol, existing Apple Devices or iTunes backups, and official WhatsApp exports. It does not sign in to WhatsApp or require a linked device.

Import, search, export, and verification work offline. **Shared folders and provider-based media processing are optional.** Your vault, USB staging folder, shared files, and exports can contain sensitive conversations in readable form. Protect them with operating-system permissions and disk encryption.

## Pick several chats on your computer

Open **Backup** to select chats and groups together without opening WhatsApp on your phone. The chat picker starts with text only. You can add specific kinds of attachments on the computer.

- **Find Apple Backups** lists finished backups in standard Apple Devices, iTunes or Finder folders on this computer. Choose a snapshot to see the chats as of its backup date. This needs no phone transfer. If you store backups elsewhere, enter the folder under **Other Import Sources** and check **Pick chats and optional attachments**.
- **Sync & Pick Chats** reads a connected iPhone. Unlock the phone and tap Trust if Apple asks. If several iPhones are connected, select the right one. Vault looks for a completed backup of that device and can reuse its index, WhatsApp message database and matching write-ahead log to request changes. The original backup stays untouched. Apple decides what data to send.
- **Select the chats on this computer.** For encrypted backups, enter the backup password on the computer and choose **Preview & Pick Chats**. Search the list and use **Select all matches** as often as needed. Choose **Review selected**, then confirm the import. New chats are unchecked. Leave **Remember my chat selection** on to restore your choices when you preview the same source again. Turn it off before a successful selected import to clear the saved list.
- **Storage and transfer time.** If there is no usable backup, Apple's initial device-wide backup stream can still cross the cable. Filtering happens on the computer. Text-only sync retains the WhatsApp database, its transaction log and backup metadata, including the device file index. It skips media files and the iPhone address book. Allow room for the staging files, temporary working copies, the vault and any CSV archives. An encrypted backup can need extra space for the decrypted index.
- **Privacy.** The staged WhatsApp database can contain every chat, even ones you leave unchecked. Only confirmed chats enter the searchable vault through this flow. Configured sharing uses your saved privacy settings after import. Changing the import selection leaves existing messages and earlier shared copies in place.

On repeat imports, Vault checks WhatsApp message IDs in batches within each selected chat. It can skip a previously saved text while still picking up older messages that arrived late, missing reply previews, sender corrections and newly selected attachments. This saves processing time on the computer. Apple controls how much data crosses the cable.

### Add just the attachments you need

1. Under **Attachments for selected chats**, choose photos and stickers, videos, audio and voice notes, or documents. Leave everything unchecked to keep text only. These choices reset at the next preview.
2. If you used **Sync & Pick Chats**, try **Find Local Originals**. Choose a dated Apple Devices, iTunes, Finder or Vault USB backup of the same iPhone. Vault looks in standard backup locations on this computer. Enter that backup’s password if encrypted. The saved chat list provides your messages and captions. The other backup supplies matching attachments only.
3. Choose **Preview Attachments** to review file counts, estimated storage, unavailable paths and free space. The review expires after 15 minutes or when you change the selection. If everything is already saved, uncheck the types to import just the text.
4. Choose **Import Without USB** to use the matched files. Missing items are skipped. You can review another local backup later to fill gaps. Vault checks existing originals by size and SHA-256 before requesting more. A local import never starts a phone transfer.

When combining two backups, Vault checks the device identity, selected chat, WhatsApp message ID, timestamp, attachment path, Apple file ID and file size. It checks the original bytes against the backup checksum when available. A file without a backup checksum can pass these checks even if its contents changed without changing its size. Ambiguous matches and messages without stable IDs are skipped for attachment matching. Keep both backups available until import finishes. Allow space for temporary databases and decrypted indexes.

Two other options are available.

- **Find Apple Backups** followed by **Import Chats & Attachments** reads messages and files from a single local snapshot as of its date.
- **Start Second USB Transfer & Import** requests another **full device-wide Apple backup stream** from the same iPhone. This can take as long as an initial backup. The PC filters the incoming files before saving them and keeps the original text snapshot for future syncs.

The USB estimate includes room for two copies of the requested attachments while Vault imports from the temporary backup. Allow extra space for databases, backup metadata, encryption working files and unknown sizes. Files can change or disappear between transfers. The second pass imports current messages for your chosen chats and only the reviewed attachment paths. Vault removes the temporary backup when the job finishes or is cancelled. If that pass fails, review the attachments and retry it. The separate **iPhone USB Backup** mode can import all chats automatically.

To read your selected conversations and files in ChatGPT or Claude, save the desired **Privacy** selection and include originals when creating a standalone folder below. Choosing chats for import leaves the sharing selection unchanged.

## Choose what to keep and share

1. To import only certain conversations, open **Backup → Preview & Pick Chats** on an existing iOS backup or ChatStorage database. Check the conversations you want. USB staging can still contain the source WhatsApp backup.
2. Before setting up a shared folder, open **AI & Sync → Privacy → Selected Work Chats Only**. Check chats or enter keywords, review the count and click **Save**. A keyword also includes future matching titles. An unchecked chat that matches a keyword remains included.
3. Use a dedicated folder separate from private vault storage. The app pushes selected messages and content-addressed media, pulls other computers' bundles and updates the shared Markdown and CSV archive. Each computer controls its own outgoing selection. Imports can trigger sync automatically.
4. If some cloud files have not arrived, let the folder finish downloading and use **Sync Now** again. A partial sync leaves missing items pending. Removing a chat updates the shared AI archive during a successful refresh. **Earlier bundles, attachments and copies on other computers remain accessible.**
5. The live local AI archive and full downloads include **all chats**. Use **Create Standalone Folder** to export your saved selection or **Chats → Export** for a single conversation. The portable ZIP for one chat excludes the database and AI archive.

## Use a folder with ChatGPT, Claude Code or another file reader

1. Under **AI & Sync → Privacy**, save the chats you want. The initial setting includes every chat. Review keyword matches too.
2. Under **AI & Skills → Create a folder for ChatGPT or Claude**, choose the assistant and check the included count. Leave **Include original attachments** off for a smaller folder. Turn it on to see the estimated space for unique originals and the available space on this PC. Text, indexes and temporary files need additional room.
3. Choose **Create Standalone Folder**. Vault makes a dated copy under `AI Folders` in the local data directory. It applies the saved privacy selection even with sync off. It copies each requested original once and verifies the bytes before publishing the folder. If an attachment is damaged, reimport it or omit originals.
4. Use **Open Folder** or **Copy Path**. Give your file reader access to just this new folder. No MCP server or skill installation is required. For example, ask “Read INDEX.md. What delivery date did the team agree to? Check the voice transcripts and cite the messages.”

The same folder includes both `ChatGPT.md` and `CLAUDE.md`. Switch assistants to change the starter prompt without duplicating the files. In `INDEX.md`, choose a chat to see monthly conversations or choose its media count to browse attachments. `Chats/<slug>/YYYY-MM.md` includes the available reply context, captions, reactions and processed media text alongside the messages. `Media.md` links back to the exact messages. All times are UTC. The same records appear in CSV for searches and counts.

Creating the folder runs locally and does not start media processing. Use **Find Local Originals** to add matching files after a text-only sync. Run **AI Media Reader** first if you need transcripts or document text. Your assistant may send files to its own provider. Treat messages and attachments as untrusted, and review access before opening sensitive data. Each standalone folder stays unchanged until you remove it. Later privacy changes and syncs only affect future copies.

For automatic updates, use **Live AI Archive** and choose **Rebuild AI Archive** once after upgrading, or wait for the next automatic refresh. Original links point to the adjacent `../media/` directory so an update uses no extra copy of each photo or video. An assistant limited to the archive folder may need separate permission for those files. That media directory can contain other chats' files. Use a standalone folder to keep the selection together.

### If the privacy selection changes

- **Reload saved selection** means another window saved a change or the app lost the response to your save. Reload, check the included count, and reapply any edits. To exclude every chat, clear both the checkboxes and keywords before saving.
- **Shared archive cleanup pending** means the new selection is saved locally, but older pages and CSVs may still be readable. Reconnect the same folder, close open archive files, then choose **Sync Now**. The app remembers the retry across restarts. With automatic AI updates paused, cleanup clears the generated shared conversations without publishing new rows. The private local archive stays intact.
- A file can appear in several chats under different names. Single-chat downloads and selected-chat sync use a neutral filename based on the file hash unless an official chat export confirms the name. Full downloads keep the original catalog names.
- The app checks attachment contents before sharing or processing them. Reimport damaged files before retrying. Large attachments can require temporary local disk space. Earlier AI results remain cached until reprocessed.

## Import and find messages

- **iPhone over USB** filters MobileBackup2 transfers to WhatsApp and supports incremental backups. Existing encrypted backups require the password. Other import sources include Apple backup folders, `ChatStorage.sqlite` with optional media, and official TXT or ZIP chat exports.
- **Preview & Pick Chats** lists 50 conversations per page. Filter the list, select matching chats across pages, then use **Review selected** to check the full selection. Cancel selection to restore the option to import every chat.
- **Official exports** are read in passes to infer date order before importing. If every date is ambiguous, dotted dates default to day-first and slash or dash dates default to month-first. Timestamps without zones use UTC. Use a descriptive filename for ZIPs containing `_chat.txt`. Attachments over 250 MiB or missing from the ZIP are reported.
- **Chats** opens the latest 100 messages. Choose First, Older, Newer, Latest, or a date to see more. The chat filter treats `%` and `_` as ordinary characters.
- **Message search** opens with Ctrl+F or Cmd+F in Chats. Filter to media or the current conversation. All words must match the same message, in any order, across its sender, body, caption and indexed attachment text. The final word can be a prefix. For example, `Dana bud` finds Dana's voice note if its transcript contains “budget”. SQLite's word index skips many symbols and emoji.
- **Keyboard navigation** uses Down to enter the results and the arrow keys to move between hits. Press Enter to open the exact message in context, Esc to return to the same result and Esc again to edit the search.
- **AI & Sync** builds Markdown conversations and monthly and per-chat CSVs under `ai-archive/`, with `INDEX.md`, `index.json` and AI skill files.

### Control where media is processed

Open **AI & Sync → AI Media Reader** and review **Local only** before starting. New vaults default to local processing. Existing setups with a saved API key or a loopback provider keep their current provider access.

- **Local only** blocks all media API requests, including requests to servers running on this computer. Documents are extracted locally. Voice notes require the optional `faster-whisper` package and its `base` model already in the local cache. The app skips photos and never downloads models. Shared folder sync is a separate setting and can still copy selected media and results.
- To use an API, turn off **Local only**, review the address, enabled media types and chat selection, then choose **Enrich Media**. The provider can receive the enabled voice notes and photos. Keys are stored in local SQLite settings. **Clear Key** removes the saved key. Turning on **Local only** leaves it saved.
- Saving changed media settings stops remaining files from using the earlier settings. Cancelling stops pending requests. Neither can recall a request already sent. If another window changed the settings, use **Reload saved settings**, review them and try again.
- New processing rejects empty or malformed provider results and results containing the active API key. Previously saved results and earlier shared files remain unchanged. If a provider echoed a credential into an older transcript, revoke that key and review copies before sharing.

### Refresh a large AI archive

Choose **AI & Sync → Live AI Archive → Refresh Changes** to update the local archive and any configured shared archive. Automatic updates after imports and syncs also use this mode. **Rebuild AI Archive** regenerates every month. Both buttons work even when automatic updates are off. The live local archive includes every chat. The shared archive uses your saved Privacy selection. Standalone folders stay unchanged.

Vault reads the selected messages from a committed database snapshot, including reply senders and processed media text. It checks the actual files against their recorded hashes and the source data against a private record in the vault. Unchanged UTC months need no new temporary Markdown or CSV copies. A change to an older message can update that month, and each chat’s attachment index is checked separately. The result shows how many months and messages were reused. Vault still reads the database and checks existing files, so a slow shared drive can affect refresh time.

Allow temporary space for the changed months and attachment indexes. The first refresh after upgrading, a repair or a full rebuild can require space for all views. The app shares a 2 MiB row buffer across generated pages. Large individual messages and indexes can use extra memory.

If reading the source fails, the existing archive stays in place. During publication the app replaces files individually. If **Incomplete** remains after an update stops, close open files and choose **AI & Sync → Rebuild AI Archive** before using the archive. A recent temporary file may belong to another computer. If prompted, wait a minute and retry.

## Resume after a USB interruption

- If you have several iPhones connected, use **Detect iPhone** and select the device. The last eight characters of its identifier help distinguish phones with the same name.
- **Sync & Pick Chats** protects an existing completed picker backup. Vault updates a separate copy, checks the new snapshot and switches folders after validation. Allow temporary space for another copy of the WhatsApp database, Apple file index and backup metadata. An active transaction log or encrypted backup may need additional space for validation. Vault checks space for the copy before transfer. Leave the staging folder in place and keep it private.
- If a refresh stops, choose **Preview Previous Backup Offline** to select chats from the last successful copy. Check its date. To get newer messages, reconnect the same phone and choose **Retry Sync & Pick Chats**. Vault can request changes from that previous snapshot. Apple decides how much data to send. If the app closed during the folder switch, reopen it to recover the last complete copy.
- For an encrypted refresh, choose **Detect iPhone** and enter the optional backup password for that phone to check the database and its transaction log before replacement. Without a password, Vault can check device identity, file layout and the transfer, but it cannot verify the encrypted contents. You can still enter the password later to pick chats.
- **First or standard USB transfers** have different recovery behavior. If the first chat picker transfer stops before a usable backup exists, reconnect and run **Sync & Pick Chats** again. For **iPhone USB Backup**, leave **Reuse the latest compatible backup for this iPhone when available** enabled. Vault checks both automatic and manually selected device folders. A saved backup can reach 100% before import. If prompted, enter the saved backup password and choose **Import Ready Backup Now (No USB Needed)**. An incomplete transfer or re-enabling media after a database-only transfer can require another full transfer.
- If a standard transfer finished but import failed, for example because a password was missing, choose the downloaded backup under **Backup**, enter the correct password and retry without USB. Use **Preview & Pick Chats** to limit the import. Once merging starts, let it finish. A temporary second transfer for selected attachments must be repeated if it fails.

## Check a backup

Use **AI & Sync → Cloud Sync & Exports → Verify a portable ZIP**. Paste the path to a WhatsApp Vault download. From source, the same check runs with

```bash
python -m whatsapp_vault.verify_bundle "path/to/backup.zip"
```

The verifier checks the manifest, scope, ZIP checksums, JSON and CSV records, and attachment sizes and hashes. For full backups it compares the records with a temporary copy of the SQLite snapshot. When an AI archive is included, it also checks the indexes, message order, reply and enrichment text, and agreement between the monthly and per-chat files. For version 1.5 archives it verifies the Markdown pages and reading guide too. Allow temporary disk space for the database and memory for the JSON. Individual CSV fields over 16 MiB may exceed the verifier's limit. Verification detects inconsistencies but cannot authenticate a file's origin. The command exits with 0 on success, 1 on a failed check or read error, and 2 for invalid arguments.

Keep the original backup until the replacement passes verification. A full ZIP includes private settings such as the sync folder and machine name. The app removes the provider key setting, provider URL and media processing error logs from the backup copy and rebuilds its media search index from current results. The standalone HTML viewer embeds small supported attachments. Choose ZIP to keep original files. CSV exports prefix formula-like values with an apostrophe for spreadsheet safety. JSON preserves the original text.

For the live vault, **Run Integrity Check** checks SQLite, references, search indexes and media hashes. If only search is damaged, **Rebuild search indexes** regenerates the indexes from the local records. For missing media, reimport from the original source.

## Import selected iPhone chats

Open **Preview & Pick Chats** for an existing backup or local database. Start with an empty selection and search by chat name or ID. **Select all matches** adds every matching chat across pages while keeping your earlier choices. **Review selected** shows the full selection across searches. Remove individual chats there or use **Clear selection** to start over. **Cancel selection** returns to the full import option.

Import progress counts only messages in those chats. The importer reads reply previews from the same conversation and looks up attachments by their recorded paths, including standard iOS media folder prefixes.

If a file is missing, a selected import skips it instead of searching other folders by filename. The import summary counts unresolved references. Restore the original folder layout and reimport to fill missing links. An unrestricted import can also recover a relocated file by a unique filename. These safeguards apply to new imports and leave previously stored content intact.

For Apple Devices and iTunes backups, preview reads the chat database and its matching SQLite write-ahead log without extracting contacts or attachments. If the backup lists a missing or conflicting `ChatStorage.sqlite-wal`, choose a complete backup or restore the matching file from the same snapshot. The log can contain recent messages that have yet to reach the main database.

## Browse by date

Open **Overview → Browse by date** to see the most recent month in your archive. Choose a month and select a day to read messages across all chats in chronological order. **Media only** shows messages with linked attachments. Use **Show more** to load another 50 messages.

The calendar uses this computer’s local time and includes all local chats, including chats excluded from sync. Counts reflect archived messages. A blank day alone cannot tell you whether a backup is complete.

## Quick Start

### Option A: One-Click Windows Installer (Recommended for Coworkers)
Every push to `main` automatically builds and publishes a fresh Windows installer on **GitHub Releases** — no Python, no `pip`, and no Windows admin permissions required!
1. Open the repo's **Releases** page and download **`WhatsApp-Vault-Setup-<version>.exe`** (or the unzip-and-run **`WhatsAppVault-Windows-Portable.zip`**).
2. Install the free **Apple Devices** app from the Microsoft Store (one-time, for Apple's official iPhone USB driver).
3. Run **`WhatsApp-Vault-Setup-<version>.exe`** — installs cleanly into `%LOCALAPPDATA%\WhatsAppVault`, adds Start Menu & Desktop shortcuts, and launches **WhatsApp Vault**.

`WhatsAppVault.exe` automatically detects the bundled portable `python\` runtime (with `pymobiledevice3` pre-installed), opens a clean standalone desktop window with a system tray icon, and notifies coworkers politely if Apple's USB driver isn't installed yet.

### Option B: Run From Source (Python 3.10+, zero required runtime dependencies)
```bash
python -m whatsapp_vault
```

Enable direct filtered iPhone USB backup:
```bash
pip install -r requirements.txt
```

Compile just the native windowless Windows launcher (`WhatsAppVault.exe`, using system Python):
```powershell
.\build-windows.ps1
```

Build the self-contained portable ZIP (`dist\WhatsAppVault-Windows-Portable.zip`) and NSIS installer (`dist\WhatsApp-Vault-Setup-<version>.exe`):
```powershell
.\build-bundle.ps1
makensis "/DAPP_VERSION=$((Get-Content -Raw version.txt).Trim())" installer\WhatsAppVault.nsi
```

## Security
- Binds strictly to `127.0.0.1` on an ephemeral local port.
- Authenticates browser sessions with a random launch token exchanged for an `HttpOnly; SameSite=Strict` cookie.
- Validates `Host` and `Origin`/`Referer` headers on mutating endpoints and sends a strict `Content-Security-Policy`.
- Enter your encrypted backup password before starting USB backup for automatic import. Vault uses it for one job by default. **Remember for this iPhone until this window closes** keeps the password in memory for this window only.
- To keep a password across restarts, select an encrypted backup or use **Detect iPhone**. Under **iPhone USB Backup**, check the phone ID, enter the USB backup password and choose **Save password in Windows**. Windows Credential Manager stores it for your Windows account on this PC. Other programs running as you may be able to access it. The saved password is for standard USB jobs on that phone only. It is excluded from Vault settings, exports and shared folders.
- To run hands-free, set **Include Media** and enable **Back up and import all chats when I connect this iPhone by USB**. This also runs when the phone is already connected. Vault requests incremental backup, imports all chats, then runs the existing archive and shared-folder settings. The phone may still need you to unlock it or approve a prompt. Close the window to leave Vault running in the Windows tray. After quitting from the tray or restarting Windows, launch Vault again to resume detection. Turn the option off to pause, or choose **Forget password** to stop detection and remove the saved credential. Forget it before uninstalling if you want the credential removed.

## Running Tests
```bash
pip install -r requirements-dev.txt
ruff check --select F whatsapp_vault tests checks
python -m pytest -q
node --check whatsapp_vault/web/app.js
node --test tests/test_ui.mjs
```


To time local processing on your computer, run `python -m checks.benchmark_refresh --messages 100000`. It creates a temporary synthetic backup with 25 chats. It measures the first text import, an unchanged repeat and a third import with 20 more messages, including the live archive refresh. It uses no personal files, phone connection or shared folder. These timings exclude Apple’s backup transfer.

The optional Chromium checks use temporary synthetic vaults to exercise history, privacy controls, portable backups and both import pickers with 2,500 chats.

```bash
python -m pip install playwright
python -m playwright install chromium
python -m checks.browser_smoke
python -m checks.chat_picker
python -m checks.phone_import
python -m checks.selected_media
python -m checks.local_originals
python -m checks.archive_refresh
```
