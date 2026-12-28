# WhatsApp Vault for Windows

Keep a searchable copy of your iPhone WhatsApp history on your PC. Find an old reply, look up a document, or export a conversation without scrolling through years of messages on your phone.

Vault runs locally in a native Windows app. You can search offline without linking a WhatsApp account, signing in to a cloud service, or setting up an AI account.

## Download

| Choose a version | Windows download | Source and guides |
| --- | --- | --- |
| **Stable · 1.12.0** for everyday use | [Installer](https://github.com/dksherizen/whatsapp-vault-windows/releases/latest) · [Portable ZIP](https://github.com/dksherizen/whatsapp-vault-windows/releases/download/v1.12.0/WhatsAppVault-Windows-Portable.zip) | [Stable source](https://github.com/dksherizen/whatsapp-vault-windows/tree/main) · [User guide](https://github.com/dksherizen/whatsapp-vault-windows/blob/main/GUIDE.md) |
| **2.0 beta · Preview 3** for testing automatic two-way sync | [Portable ZIP](https://github.com/dksherizen/whatsapp-vault-windows/releases/download/beta-2.0.0-preview.3/Vault-2.0-beta-portable.zip) · [Release notes](https://github.com/dksherizen/whatsapp-vault-windows/releases/tag/beta-2.0.0-preview.3) | [Beta source and setup](https://github.com/dksherizen/whatsapp-vault-windows/tree/beta/2.0) · [Test report](https://github.com/dksherizen/whatsapp-vault-windows/releases/download/beta-2.0.0-preview.3/Beta-report.html) |

The Windows downloads include Python. For a portable build, extract the **entire ZIP** to a local folder before opening the app. GitHub’s **Code → Download ZIP** contains source files for developers.

## What you can do

- **Back up in stages.** Use Quick Backup for messages and replies. Run Media Backup separately for available photos, videos, voice notes and documents. Later imports keep previously saved messages and originals.
- **Find a conversation.** Search across chats, narrow the results to one person or group, jump to a date, or browse attachments.
- **Make a folder for an AI assistant.** Choose which chats to export, with or without original files. Markdown guides and indexes help file readers such as Claude or ChatGPT locate relevant conversations. Creating the export needs no API key.
- **Try two-PC sync in Preview 3.** Pair a dedicated folder through Google Drive for desktop, OneDrive or Dropbox. Vault exchanges changes on launch, after imports and every five minutes while running, including in the Windows tray.

## First backup

1. Install the stable Windows app. For USB backups, install **Apple Devices** from the Microsoft Store for the iPhone driver.
2. Open **Backup**. Connect and unlock your iPhone, approve any prompts, then choose **Quick Backup**. Already have an Apple Devices or iTunes backup? Click **Choose backup folder** and select that backup instead.
3. Open **Chats** and search for a message you recognize. Run **Media Backup** if you also want the available attachments.

The first transfer can take a while. Apple controls how much data crosses the cable. Vault can preserve disappearing messages captured before expiry, but it cannot recover messages or files absent from every source.

## Privacy and backups

Your vault, exports and shared folders can contain readable private messages. Review your selection before sharing. A messages-only export can include previously extracted text. Anyone with access to a sync folder can read its contents.

Keep an independent backup. The beta uses a separate profile and has been tested with simulated computers. End-to-end delivery between two physical PCs with independent cloud clients still needs verification.

## Explore the project

[Windows launcher](https://github.com/dksherizen/whatsapp-vault-windows/tree/main/launcher) · [Import, storage and sync code](https://github.com/dksherizen/whatsapp-vault-windows/tree/main/whatsapp_vault) · [Tests](https://github.com/dksherizen/whatsapp-vault-windows/tree/main/tests) · [Build and test instructions](https://github.com/dksherizen/whatsapp-vault-windows/blob/main/GUIDE.md#running-tests)

This is an independent project and is unaffiliated with WhatsApp or Meta. Please use synthetic examples when reporting issues. Leave chats, device identifiers, passwords and backup files out of public reports.
