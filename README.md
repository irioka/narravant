# NARRAVANT

**Bring more stories to more people.**

[日本語](README.ja.md)

Version: **0.12.0** — see [CHANGELOG.md](CHANGELOG.md).

NARRAVANT is a lightweight, local-first application that uses AI to turn novels and screenplays into [Fountain](https://fountain.io/) audiobook scripts with **narration, character dialogue, and acting directions**, then reads them aloud with Gemini TTS.

NARRAVANT plans and writes novel adaptations with the original **events, character states, and foreshadowing** in view. It also automatically generates delivery instructions for **Gemini 3.8 Flash TTS's style field and inline tags**. Existing screenplays keep their story and scene order while their narration, dialogue, and delivery notation are prepared for reading.

**One Gemini API key covers script generation, voice design, and speech.** The app uses SQLite for local storage. It runs without a GPU, a local model download, or a separate database server. Gemini API calls are billed separately.

Story analysis includes a synopsis, five turning points, and an emotional arc. Background music and sound effects are not supported.

## Download the desktop app

**[Download the latest desktop release from GitHub](https://github.com/irioka/narravant/releases/latest).** The packages include the runtime.

- **Windows 11 x64** — Extract the entire ZIP and run `NARRAVANT.exe` from the extracted folder. The executable is unsigned, so Windows may show a SmartScreen warning on first launch.
- **macOS (Apple silicon)** — Open the DMG and drag NARRAVANT to Applications. See the release notes for installation details.

You can also install NARRAVANT from [itch.io](https://irioka-dev.itch.io/narravant) with the [itch desktop app](https://itch.io/app). GitHub and itch.io are updated separately.

Enter your Gemini API key in Settings. The operating system protects the key. You can open, edit, save, and export local documents and import Native JSON without an API key.

## Screenshots

| Analysis workbench | Five turning points |
| --- | --- |
| ![NARRAVANT 0.3.1 in English: Oz script, emotional arc, playback controls, and character profiles](docs/images/workbench-en.png) | ![NARRAVANT 0.3.1 in English: turning point details for Oz](docs/images/turning-points-en.png) |

Sample: *The Wonderful Wizard of Oz*, Chapters 6–9, by L. Frank Baum ([Project Gutenberg, eBook #55](https://www.gutenberg.org/ebooks/55)).

### Demo

https://github.com/user-attachments/assets/857be910-ec02-4969-8bbf-928e0b68de57

> Sample: *The Wonderful Wizard of Oz*, Chapters 6–9, by L. Frank Baum. Source: [Project Gutenberg, eBook #55](https://www.gutenberg.org/ebooks/55).

## Features

- **Audiobook scripts** — Set an estimated playback limit when importing a novel or screenplay (`.txt`, `.pdf`, `.fountain`, or `.fdx`). Optional instructions can guide what the adaptation emphasizes, keeps, or omits. Novel adaptation uses source events, character states, foreshadowing, and related scenes to prepare narration, dialogue, and acting directions in Fountain format. Native JSON restores the saved script with the limit and instructions disabled.
- **Shortened editions** — Set an estimated playback limit and optionally specify what to keep or omit when generating a shortened edition. The completion dialog shows the estimated duration or explains when it cannot be estimated.
- **Context-aware performance review** — After import and analysis, review the completed script against the full story context and add short acting directions or inline tags where useful. Preserve spoken text, speakers, and scene order. Playback sends sustained directions through `speechMetadata.style`, supports delivery changes within a turn, and retains all 40 recommended inline tag spellings.
- **Narrator delivery** — Enter a temporary narrator delivery beside Scene number, then start playback. Local scene directions take precedence. The setting is not saved, and its input and Clear button are disabled during playback. Character dialogue keeps its own delivery.
- **Story analysis** — Generate and keep a synopsis, five turning points, and an emotional arc from the uploaded work.
- **Voice design** — Ground character voice traits in the original novel or screenplay, retaining age impressions, timbre and accent even when introductions are omitted from the generated script. Edit voice qualities and default delivery separately in English or Japanese, create a voice with Gemini, and assign it per speaker. Gemini retains stateful custom voices for one year after their last use; using a voice for TTS resets this period ([Google's guide](https://ai.google.dev/gemini-api/docs/generate-content/speech-generation)).
- **Voice management** — Assign existing voices to the narrator or characters, or delete them from Gemini.
- **Script editing** — Find text, replace one match or all matches, and undo or redo edits. Right-click the script to cut, copy, paste or select all.
- **Playback intervals** — Adjust scene, speaker-change, and narrator-sentence pauses for the next Play. These settings last only while the document stays open.
- **Pronunciation Dictionary** — Maintain pronunciations per document with Japanese kana, English letter spelling (`A P I`), or English respelling (`NAS-uh`). Non-Native import proposes initial entries; you can regenerate, add, edit, or delete them. Confirmed entries are always used for playback, while `{{word|pronunciation}}` takes priority for that occurrence. Changes affect only the TTS copy and do not guarantee every reading or intonation.
- **Real-time playback** — Synthesize each utterance in script order with Gemini TTS and stream it over WebSocket. Generated audio is not stored; playback is regenerated each time.
- **Local-first storage** — Scripts, voice traits, voice assignments, analysis, and pronunciation dictionaries are saved locally. Native JSON includes the pronunciation dictionary when you export and import a document.
- **Bilingual UI** — Switch the interface between English and Japanese.

## Tech Stack

- **Backend** — Python 3.12+, FastAPI, SQLite (with `sqlite-vec` for valence similarity search), Google Gemini (analysis, Voice Design, and TTS).
- **Frontend** — React 19, TypeScript, Vite, Tailwind CSS, i18next (English / Japanese).
- **Desktop** — Electron.
- **Tooling** — `uv` for the backend, `npm` for the frontend, `make` targets for setup, run, test, and lint.

## Setup and Getting Started

### Web version

#### Prerequisites

- **Python 3.12+** and [`uv`](https://docs.astral.sh/uv/).
- **Node.js 24** (see `.nvmrc`) and `npm`.
- **`make`** (used by the setup and run commands below).
- A **Google Gemini Developer API key** with billing enabled.

#### 1. Environment Configuration (.env)
Copy `.env.example` to `.env` and configure the required environment variables:
```bash
cp .env.example .env
```
- `GEMINI_API_KEY`: **Required**. Your Google Gemini Developer API key.
- `SQLITE_DB_PATH`: Path to the local SQLite database file (default: `./runtime/library/narravant.sqlite3`). Relative paths are resolved from the repository root (the directory containing `.env`).

For the supplied local setup, keep the other defaults and replace the `GEMINI_API_KEY` placeholder. Model selection and other generation/analysis settings are in [backend/config.yaml](backend/config.yaml) (restart the backend after changing it).

> [!WARNING]
> **API Billing Notice**
> Calling the Gemini APIs (screenplay analysis, custom Voice Design, and TTS speech generation) will incur billable usage on your Google Cloud / Google AI Studio account. There is no in-app cost estimator or billing UI; please monitor your usage in the Google AI Studio console.

#### 2. Startup (Two Processes)
Start the backend (FastAPI on port 8000) and frontend (Vite on port 5173) together:

```bash
# Initialize dependencies
make init

# Start the backend and frontend
make run
```
Open `http://localhost:5173` in your browser.

To run each process separately, use `make dev-backend` (FastAPI on port 8000) and `make dev-frontend` (Vite on port 5173).

## Basic Usage

1. **Import** a novel or screenplay (`.txt`, `.pdf`, `.fountain`, `.fdx`, or Native JSON). You can close progress and work on another document while Import runs. Return through the Import icon and choose **Open result** when ready. NARRAVANT confirms before replacing unsaved edits or stopping playback.
2. **Review the analysis** — synopsis, five turning points, and the emotional arc. Edit and save as needed.
3. **Design or reuse voices** — write voice traits for the narrator and each character, generate voices with Gemini, or preview and assign an existing voice. Open **Manage Voices** in the toolbar to see the voices in your current Gemini project.
4. **Play** — once all speakers have voices, start real-time playback from the current paragraph using the current script and voice assignments, even before Save. The editor highlights and auto-scrolls to the spoken text.
5. **Export / import** via Native JSON to move a document between local databases.

To change the UI language, use **en / ja** in the web version or **View → Language** in the desktop version.

## Development

- `make test` — run backend (`pytest`) and frontend (`vitest`) tests.
- `make lint` — run `ruff` (backend) and the frontend linter.
- `make clean` — remove the backend virtual environment and the frontend dependencies and build output.

## Project Structure

```
backend/    FastAPI service: API, analysis/adaptation, Voice Design, TTS, local storage
frontend/   React + Vite web client (analysis workbench, playback, bilingual UI)
desktop/    Electron host and desktop packaging
VERSION     Single source of truth for the release version
```

## Versioning

This project follows [Semantic Versioning](https://semver.org/). The release version is defined in [`VERSION`](VERSION); see [`CHANGELOG.md`](CHANGELOG.md) for release notes.

## References

See [REFERENCES.md](REFERENCES.md) for the research and technical specifications behind NARRAVANT, their use, and their limits.

## Contributing and reporting

See [Contributing](CONTRIBUTING.md) for bug reports and suggestions. You can also read the [security policy](SECURITY.md) and [accessibility statement](ACCESSIBILITY.md).

If you'd like to support NARRAVANT's development, you can do so through [GitHub Sponsors](https://github.com/sponsors/irioka).

## License

The software is licensed under the [MIT License](LICENSE), Copyright (c) 2026 Masayuki Irioka. It does not grant rights to imported books, third-party assets, or generated audio. You are responsible for permission to adapt and distribute the material you use.
