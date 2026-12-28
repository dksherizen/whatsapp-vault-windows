# WhatsApp Vault 2.0.0 Windows test build

For a source checkout, run start-windows.bat with Python 3.12 installed. For a portable build, extract the whole ZIP to a fresh local folder. Start WhatsAppVaultBeta.exe. The python and whatsapp_vault directories must remain alongside the program. No installer is needed. This build has no in-app release checks or installation options.

The separate local profile lives under %LOCALAPPDATA%\WhatsAppVault-Beta2. An empty list on first launch is expected. There is no automatic import of the installed vault. Closing hides the window. Use Quit Vault 2.0 Beta in the tray to exit.

## Preview 3 automatic sync

Quit the older beta from its tray menu, extract this ZIP to a new directory and open WhatsAppVaultBeta.exe on each PC. Existing beta profiles reuse their saved folder and outgoing selection. If you need to change those before the next automatic pass, do that in the earlier beta first.

A paired Vault receives and sends changes on launch, on connection, after imports and every five minutes while running, including when hidden in the tray. Quitting stops checks. Keep your desktop cloud client running. **Folder checked** records a local pass. Your provider may still be transferring files. Use **Sync now** for an immediate pass. Delayed files and unavailable folders are retried. Check Storage for conflicts. Save or reload privacy edits to resume periodic checks. Imports use saved settings.

The outgoing selection limits what this PC sends. A receiving PC can read everything in the shared folder. Deletions are not mirrored. Keep this unencrypted folder private and retain separate backups.

## Import from previous Vault

On the original computer, open **Backup → Import from previous Vault** in an empty local beta. Wait for any previous backup to finish. The button copies the earlier Windows profile on this computer, including saved originals. It does not contact the phone. It reads a snapshot of the earlier database and verifies the originals. It leaves the original files and previous cloud settings alone.

The import is one-time. A later backup made in the older application does not flow into the beta. Use Storage to check the outgoing selection before connecting a new cloud folder. Existing generated CSV archives are separate and are unsuitable for pairing. If a transfer is interrupted, identical copied originals can be reused on retry. The import refuses an occupied or paired destination.

On a second PC, use **Storage → Set up cloud sync** and the same already-populated folder. The first sync starts automatically. The other PC does not need another import from the old app or the phone. When setting up a beta on a shared computer, remember the vault is a full readable copy available to that Windows user.

## Use only disposable test data

1. Leave your regular Vault, phone backups and existing cloud folders alone. Use synthetic copies for evaluation.
2. For a test iPhone backup folder, choose Backup, then Choose backup folder. Check the path and use Preview before deciding whether to merge. Quick Backup is messages first. Retrieving media is separate.
3. In Storage, choose the outgoing chats under Privacy. This also scopes the local AI index. Use Local only unless testing sync.
4. On the first test PC, choose a new empty folder inside a synced drive. On other test PCs, wait for Vault2-beta.id to arrive from the first PC. Only connect once the marker is visible. Keep the contents available offline.
5. Wait for automatic checks or click Sync now on the writers and then the readers. Recheck after the cloud client finishes. All incoming chats in this folder can be read. Sharing is unencrypted. Removing a chat from your selection or disconnecting does not retract past copies.
6. Review deferred messages, incoming bundles and differences. Incoming conflicting text is held separately. The main chat keeps its previous version. There is no automatic conflict resolution.
7. AI access offers a local index and optional standalone folders with or without original files. The live index can link to adjacent local originals. Give a reader just a messages-only export if it should not receive the originals. Archive pages use UTC. Windows displays local time.
8. Keep an independent versioned backup. This beta has not been qualified across two physical PCs.

## For developers

The separate source ZIP includes build-windows.ps1, tests and isolated checks. Use the Windows build script for the native executable. The source ZIP excludes the release workflow. The installer is deliberately disabled. The checks folder contains beta_matrix.py for the large simulation and independent_pcs.py for the multi-process test. Run them as modules with no arguments for local disposable tests. A supplied directory must be new and is retained. No personal vault or cloud account is required.