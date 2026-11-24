# Third-party notices

The [project license](LICENSE) covers the Universal Inbox source. Section 13 specifies the corresponding-source offer for users who interact remotely with a modified version. Bundled components keep their own licenses and notices. [Source provenance](docs/source-provenance.json) records the upstream inputs and asset hashes.

| Component | License and source |
| --- | --- |
| PDF.js 6.5.438 and PDF.js decoder wrappers | Apache-2.0. [Bundled notice](src/universal_inbox/web/vendor/pdfjs/LICENSE) · [PDF.js source](https://github.com/mozilla/pdf.js/tree/v6.5.438). |
| Adobe character maps | Adobe redistribution notice. [Bundled notice](src/universal_inbox/web/vendor/pdfjs/cmaps/LICENSE) · [PDF.js character maps](https://github.com/mozilla/pdf.js/tree/v6.5.438/external/bcmaps). |
| PDFium standard font resources and JBIG2 | Preserve the included BSD-style notices. [Standard fonts notice](src/universal_inbox/web/vendor/pdfjs/standard_fonts/LICENSE_FOXIT) · [JBIG2 notice](src/universal_inbox/web/vendor/pdfjs/wasm/LICENSE_JBIG2) · [PDF.js wrapper notice](src/universal_inbox/web/vendor/pdfjs/wasm/LICENSE_PDFJS_JBIG2). |
| OpenJPEG | BSD-2-Clause and the PDF.js wrapper notice. [OpenJPEG notice](src/universal_inbox/web/vendor/pdfjs/wasm/LICENSE_OPENJPEG) · [PDF.js wrapper notice](src/universal_inbox/web/vendor/pdfjs/wasm/LICENSE_PDFJS_OPENJPEG). |
| Liberation Sans 2.1.5 | OFL-1.1. Unmodified upstream fonts replace the four Liberation Sans fallback files from the PDF.js distribution. [Bundled notice](src/universal_inbox/web/vendor/pdfjs/standard_fonts/LICENSE_LIBERATION) · [Liberation Fonts source and release](https://github.com/liberationfonts/liberation-fonts/releases/tag/2.1.5). |
| Barlow and Barlow Condensed | OFL-1.1. [Barlow notice](licenses/font-barlow.txt) · [Barlow Condensed notice](licenses/font-barlow-condensed.txt) · [Font project](https://github.com/jpt/barlow). |
| File type icons (Square Outline subset) | Upstream MIT license with collection provenance and attribution caveats. [License](licenses/file-icon-vectors-MIT.txt) · [Notice](licenses/file-icon-vectors-NOTICE.md) · [Pinned source](https://github.com/dmhendricks/file-icon-vectors/tree/9b4b95928f7ff8d73bf45edf34862386e3c48ea5/dist/icons/square-o). |
| DM Mono | OFL-1.1. [Bundled notice](licenses/font-dm-mono.txt) · [Font project](https://github.com/googlefonts/dm-mono). |

Python and JavaScript dependencies are declared in [pyproject.toml](pyproject.toml), [package.json](package.json) and [package-lock.json](package-lock.json). Use their package notices for distribution. Electron includes Chromium and its notices. Binary releases must carry the notices for their resolved runtimes and dependencies. Nextcloud and Paperless-ngx run as independent services and are obtained and licensed separately.
