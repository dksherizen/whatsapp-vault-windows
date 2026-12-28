# WhatsApp Vault 2.0 for Windows

**Beta branch for testing with disposable data.** This branch does not change the installed Windows app or publish an update. The beta will start with an empty local profile. Keep v1.12 and independent backups while evaluating.

## Preview 2

[Download the portable ZIP with Python included](https://github.com/dksherizen/whatsapp-vault-windows/releases/download/beta-2.0.0-preview.2/Vault-2.0-beta-portable.zip). Extract everything to a fresh folder and open WhatsAppVaultBeta.exe. Quit any previous beta from its tray icon first. Both previews use the same local beta profile.

**Backup → Import from previous Vault** copies an older local Windows Vault into an empty beta. To receive an existing beta sync folder on another PC, use **Storage → Set up cloud sync → Sync now** instead. See [the migration guide](BETA.md).

## Start on a second PC

In a new directory, use PowerShell to get this branch.

```powershell
git clone --branch beta/2.0 --single-branch https://github.com/dksherizen/whatsapp-vault-windows.git Vault2
Set-Location Vault2
.\start-windows.bat
```

The script builds the native executable with the Windows .NET Framework compiler and starts it. It requires Python 3.12 with python.exe on PATH. For optional USB functionality install the packages in requirements.txt in an isolated Python environment first. To make a standalone distribution instead, use build-bundle.ps1 in a clean working directory. That script downloads Python and dependencies.

## Test storage

Local only is the default. The beta uses its own local profile under `%LOCALAPPDATA%\WhatsAppVault-Beta2`. Use **Storage → Privacy** to choose what leaves the PC. Choose a fresh folder inside a desktop cloud client for a trial. Pair the second machine only after **Vault2-beta.id** arrives. All incoming records can be received and the shared files are readable by anyone with folder access. Disconnecting does not remove earlier copies. Do not use a v1 vault or existing backup directory for a beta sync trial.

The native application supports message-first backups, separate attachment handling, scoped index generation, two export modes, conflict review and a maximized window. See [BETA.md](BETA.md) for details. A single-PC simulation cannot certify multiple independent cloud clients. Cross-device reliability is still being tested.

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