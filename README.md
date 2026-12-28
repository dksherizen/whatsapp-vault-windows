# WhatsApp Vault for Windows · 2.0 release candidate

Search iPhone WhatsApp history on Windows, save original attachments, and keep two local vaults in sync through a shared cloud folder. This beta uses a separate profile from the stable app.

**[Download Preview 4 for Windows](https://github.com/dksherizen/whatsapp-vault-windows/releases/download/beta-2.0.0-preview.4/Vault-2.0-beta-portable.zip)** · [Preview 4 release notes](https://github.com/dksherizen/whatsapp-vault-windows/releases/tag/beta-2.0.0-preview.4)

Previous build · **[Download Preview 3 for Windows](https://github.com/dksherizen/whatsapp-vault-windows/releases/download/beta-2.0.0-preview.3/Vault-2.0-beta-portable.zip)** · [Release notes and checksums](https://github.com/dksherizen/whatsapp-vault-windows/releases/tag/beta-2.0.0-preview.3) · [Test report](https://github.com/dksherizen/whatsapp-vault-windows/releases/download/beta-2.0.0-preview.3/Beta-report.html) · [Stable version](https://github.com/dksherizen/whatsapp-vault-windows/tree/main)

## One folder for your Vault

Choose **Storage → Choose folder**, pick an empty private folder and select **Save and continue**. Local folders work offline. To sync across PCs, pick the same shared folder on both. Vault writes original files to `media`, sync data to `bundles` and readable Markdown and CSV pages to `Chats/PC-…`. Each PC maintains its own pages for its selected chats.

Existing pairings keep syncing as before. To add readable files, use **Change location** and select your current folder again. Changing to a different folder leaves the previous copy in place. The working database stays private on this PC.

On **Backup**, Vault now shows the current step and its percentage when available. When a transfer has finished but still needs a password, enter it and choose **Import Ready Backup Now**. To reuse a saved copy after restarting Vault, select it under **Existing backup** and choose **Import all without USB**. Only start Quick Backup or Media Backup to fetch changes from the iPhone.

**Copy full log** and **Save log** include every recorded event in the current session. Review the text for private details before sharing. The beta uses the same local profile as Preview 3.

## Start here

1. Quit any previous beta from its tray menu. If already paired, review the saved outgoing chat selection before upgrading. Sync starts automatically.
2. Extract the entire ZIP to a fresh local folder. Run **WhatsAppVaultBeta.exe**. Python is included. Existing beta users keep their profile.
3. On the original PC, choose **Backup → Import from previous Vault** to copy saved chats and verified originals into an empty, unpaired beta. For a fresh iPhone import, use **Quick Backup** for messages and **Media Backup** for attachments.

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

The script builds the native executable with the Windows .NET Framework compiler and starts it. It requires Python 3.12 with python.exe on PATH. For optional USB functionality install the packages in requirements.txt in an isolated Python environment first. To make a standalone distribution instead, use build-bundle.ps1 in a clean working directory. That script downloads Python and dependencies.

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
