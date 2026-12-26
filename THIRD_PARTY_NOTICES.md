# Third-party notices

Agent Live Panel and its DSH plugin are licensed under the Apache License 2.0
(see `LICENSE`). The Windows x64 executable is a PyInstaller one-file bundle
that contains the third-party components listed below. These notices and the
full license texts under `licenses/` are included with the GitHub Release
assets and inside the published npm plugin package.

## Components in the Windows x64 executable

| Component | Version | License information | Included text |
| --- | --- | --- | --- |
| CPython | 3.13.0 | Python Software Foundation License 2.0, plus the third-party notices for libraries shipped in the Windows distribution (including OpenSSL, libffi, zlib and Microsoft Distributable Code terms) | `licenses/Python-3.13.0.txt`, `licenses/Python-3.13.0-full-license.html` |
| Pillow | 13.0.0 | MIT-CMU license, plus the licenses for codec libraries bundled in the wheel (Brotli, FreeType, HarfBuzz, Little CMS, libavif, libjpeg-turbo, libpng, libwebp, OpenJPEG, TIFF, xz and zlib-ng) | `licenses/Pillow-13.0.0.txt` |
| pywin32 | 312 | Copyright and license notices supplied by the pywin32 project | `licenses/pywin32-312/` |
| PyInstaller bootloader | 6.22.3 | GNU GPL v2 or later with the PyInstaller Bootloader Exception | `licenses/PyInstaller-6.22.3.txt` |
| Microsoft Visual C++ runtime / Windows UCRT redistributable files | as bundled by CPython 3.13.0 | Microsoft Distributable Code terms included in the CPython distribution license | `licenses/Python-3.13.0.txt` |

The CPython license file applies to the Python runtime and to third-party
libraries distributed with it. The Pillow license file lists and reproduces
the licenses of the optional codec libraries present in the official binary
wheel.

## Build tooling

The following packages were used to build and validate the release. Their
license texts are included with the license archive for completeness; they are
not a separate application runtime dependency of the installed panel.

| Component | Version | License text |
| --- | --- | --- |
| pywin32-ctypes | 0.2.3 | `licenses/pywin32-ctypes-0.2.3.txt` |
| PyInstaller hooks contrib | 2026.11 | `licenses/pyinstaller-hooks-contrib-2026.11.txt` |

When a pinned dependency is upgraded, refresh this file and the matching texts
under `licenses/` together with the release build.
