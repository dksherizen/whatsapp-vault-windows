# WhatsApp Vault 2.0.2 for Windows

For a source checkout, run start-windows.bat with Python 3.12 installed. For a portable build, extract the whole ZIP to a fresh local folder. Start WhatsAppVault.exe. The python and whatsapp_vault directories must remain alongside the program. The installer adds a separate WhatsApp Vault 2.0 shortcut. This build has no in-app release checks or installation options.

The separate local profile lives under %LOCALAPPDATA%\WhatsAppVault-Beta2. An empty list on first launch is expected. There is no automatic import of the installed vault. Closing hides the window. Use Quit Vault 2.0 in the tray to exit.

## Backup and import

Wait for any running import to finish before switching versions. Quit the prior beta from its tray menu. Extract the new ZIP to a new folder. Do not move or replace the local profile. A paired profile resumes automatic sync on launch.

- **USB progress** shows the current step. A transfer step at 100% can still be followed by iPhone confirmation, verification and import. During steps without a reliable total, Vault shows the activity instead of an estimate.
- **Quick Backup** and **Media Backup** import automatically and use your saved privacy and sync settings. When Vault recognizes an encrypted iPhone backup, it asks for the password before transfer. Enter your backup password and press **Enter**.
- **Backup saved** means the transfer is on this PC. If Vault first detects encryption after the transfer or needs a corrected password, enter it and press **Enter** to finish the same import. You can disconnect the iPhone.
- **Remember password on this PC** saves a verified password for one iPhone in Windows Credential Manager after a successful encrypted import. Leave the password field blank on future USB backups for that iPhone. **Automatic Quick Backup on USB connection** stays off unless you enable it. Use **Forget password** there to remove the saved password.
- **Existing backup** lists completed transfers from this 2.0 profile. The list refreshes when a transfer ends. Choose a saved entry and **Import all without USB**. For a chat-selection backup, use Preview and choose chats. An incomplete transfer stays unavailable.
- **Import complete** shows message and media counts. Unmatched attachment references are counted separately. More than one reference can point to the same file. Choose **Open Chats** to inspect your history.
- **Copy full log** copies all recorded events, even when you scroll up. **Jump to latest** resumes following new entries. **Save log** writes a new local text file. Save before quitting or starting a new job. Treat logs as private.

## Storage and sync

**Advanced** shows the local profile folder and total counts. Use **Open working copy** to find vault.db and the media folder. Keep them together on this PC. The separate outgoing selection shows what may be sent. **Privacy settings** opens the privacy controls.

1. Choose **Choose folder**, pick a private synced folder, review the destination and counts, then select **Save and continue**. Sync starts immediately. **Change location** leaves previous files intact. Existing 2.0 pairings automatically create readable files under `Chats/PC-…` during sync. **Open AI-readable chats** opens this PC’s index and monthly files. Start with `chats_index.csv`, then use just the relevant chat and month. Pages are regenerated from this PC’s outgoing selection. Do not edit generated files. The folder is unencrypted.
2. Watch the current step on **Storage**. Percentages and remaining counts apply to that step. Elapsed time covers the whole folder check. Originals are verified before messages are published. A large first transfer can take time.
3. **Folder up to date** means Vault finished the local exchange. **Last successful folder sync** excludes failed and incomplete attempts. Later checks with no new messages keep the previous transfer summary.
4. Check **Google Drive for desktop → Sync activity** in the Windows taskbar to verify that uploads have finished. Vault cannot see Google’s upload queue. On a second PC, let Drive finish downloading, then check a few chats and attachments.

## Automatic sync

Quit the older beta from its tray menu, extract this ZIP to a new directory and open WhatsAppVault.exe on each PC. Existing beta profiles reuse their saved folder and outgoing selection. If you need to change those before the next automatic pass, do that in the earlier beta first.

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