# User guide

## Add and find files

Choose files or a folder, or drop files anywhere in the desktop Inbox window. You can supply tags, a supporting note, and a related URL before starting an upload. Paperless tags already visible to the service account can be offered as suggestions when configured. A link is metadata saved with the upload.

The queue shows progress and lets you retry a failed upload. The owner interface groups saved uploads under a collapsible list. On Android, keep the appâ€™s browser data to retain pending drafts and upload history. The local owner limit defaults to 2 GiB per file. The Android API caps uploads at 64 MiB, and a generated scan PDF is limited to 50 MiB. A network gateway can impose a lower request size. Supported formats and preview limits are independent of whether the original can be stored.

Use the header search to find records across the Inbox, including when another tab is selected. Open a result, double-click a file for the larger preview, or download its original. The upload accepts arbitrary files. Exact duplicates use the first saved record, including its metadata.

## Preview formats

| Files | What the Inbox shows |
| --- | --- |
| PDF | Page preview up to 64 MiB. Password-protected files may require opening the original locally. |
| PNG, JPEG, GIF, WebP, BMP, AVIF | Image preview up to 32 MiB. |
| DOCX, XLSX, PPTX, ODT, ODS, ODP | A bounded content extract up to 24 MiB input. Complex formatting and spreadsheet calculations require the original application. |
| DOC, XLS, PPT, TIFF | A Paperless archive PDF when an eligible item has been archived and its archive is available. |
| ZIP | Bounded entry list up to 24 MiB input. |
| TXT, Markdown, CSV, TSV, JSON, XML, EML, ICS, VCF | Bounded plain text or a parsed preview where supported. |
| ASCII DXF | Lines, polylines, circles and arcs up to 16 MiB. |
| OBJ, STL, GLB, self-contained glTF | Wireframe geometry up to 16 MiB. External buffers and advanced glTF extensions require other tools. |
| WAV, MP3, Ogg, Opus, FLAC, MP4, M4A, MOV, WebM | Playback up to 64 MiB when the browser supports the codec. |
| Other files | Filename, size, detected file category, and original download. |

The optional **Analyse** action reads bounded plain text. PDF viewing uses bundled PDF.js. OCR for scanned documents is performed by Paperless-ngx when connected. The Inbox does not execute uploaded files.

## Scan or share from Android

Open the authenticated mobile URL in a supported Android Chromium browser. Install the web app and select it from the Android share menu where the browser supports Web Share Target. The app also accepts files selected directly.

Open the scanner, take a page, and adjust the crop or rotation in its preview. Repeat for additional pages. Confirm the order and add the resulting PDF to the existing queue. Select a completed upload in the history to see its status or reopen the file when the Inbox still has the original.

The app uses browser storage for drafts. An Android installation, the OS share menu, and camera behavior depend on the real device, browser, and valid HTTPS. The iPhone can use compatible browser pages and file selection. Native iOS sharing is outside the current feature set.

## Watch a folder on Windows

In **Verbindungen â†’ Watchdog**, choose a dedicated folder, such as `Inbox Drop`. Preview a rule to see the files it would consider. Enable Copy and keep the Windows app running. Inspect the folderâ€™s history to see whether a file was copied, skipped, or failed. A pause applies to that rule.

Copy is the recommended watched-folder action. The optional Recycle Bin behavior for a direct native file drop is separate. It requires explicit configuration, safe source-path checks, and a byte-verified Nextcloud copy. The Inbox keeps its stored original. Folder drops and browser uploads do not give the application a source path suitable for recycling.

## Read the fileâ€™s status

The Inbox checks its own stored original independently of the other services. Nextcloud reports whether the file copy was verified. Paperless reports whether an eligible document was queued, archived, or needs intervention. Open the detail panel for the reason and available action. A green receipt applies to the configured steps for that file.

Nextcloud copies do not replace personal sync settings or connect to the phoneâ€™s camera roll. Your personal Nextcloud and Paperless logins remain separate from the service credentials used by the Inbox. Changes detected in linked provider records are reflected in the Inboxâ€™s status. The Inbox does not mirror arbitrary files back from these services.


## Large-folder review limits

Folder review displays 100 entries per page and allows up to 1,500 selected files in one review package. Only selected metadata is saved by this preparation step; it does not upload the source contents to Nextcloud. Folder handles and unsubmitted selections last for the current browser session.

Chrome and Edge's directory picker and folder drops avoid recursively preparing the whole archive. Browsers without the directory API warn before the recursive picker. Legacy folder-drop implementations, particularly WebKit, may enumerate all immediate children internally even though the display is paged; no subfolder traversal is performed. Prefer Chrome or Edge for very large flat archives.
