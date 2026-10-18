[中文](README.md) | English

# Tidemark

Turn public Douyin, YouTube and Bilibili videos into web-verified Obsidian notes — a local-first, native macOS app.

| Feed links | Job progress |
|---|---|
| ![Welcome page: Clawd holds up three links and waits for "Start!"](docs/images/welcome-feed-links.png) | ![Jobs page: several jobs in the sidebar, one verifying claims on the web](docs/images/job-progress-verifying.png) |
| **Draft preview** | **Settings → General** |
| ![Draft preview: key takeaways, added context, a table, Mermaid and an "Unverified" callout](docs/images/draft-preview.png) | ![Settings, General page: language, appearance, speech to text, video understanding and the usage notice](docs/images/settings-general.png) |

> The screenshots are offline previews rendered during development, shown with the Chinese interface. They miss a few thin ink strokes and the backing of glass buttons; the real app is the reference. The interface is also available in English.

## What a note looks like

This is an **illustration**, not output from a real video. It shows how a note is structured:

```markdown
# Why compound interest needs time

> [!abstract] Key takeaways
> Most of the effect of compounding comes late.
> - Growth is slow in the first years
> - The gap widens the longer you hold

## How compounding snowballs

The author says the gains in the first 5 years are barely visible.

> [!tip] Added context
> A compound-growth curve is flat at first and steep later; the "rule of 72" gives a rough doubling time.

| Years | Principal | Annual return | Ending value |
|---|---|---|---|
| 5 | 100,000 | 8% | 147,000 |
| 20 | 100,000 | 8% | 466,000 |

The author says investing daily triples your returns.

> [!warning] Unverified
> "Investing daily triples your returns" conflicts with the sources found. Check it yourself before citing or acting on it.

## Summary

Start as early as you can.
```

Notes are written as articles, not transcripts: the outline follows the kind of content, structure is carried by headings, tables and Mermaid diagrams, background knowledge goes into "Added context" callouts kept apart from what the video says, and only outside claims that web sources contradict are marked "Unverified". You see the draft before anything is written to the vault, and you can edit it and choose the folder.

## Features

- **Three platforms**: single public videos on Douyin, YouTube and Bilibili (including b23.tv short links); no browser cookies, no signed-in sessions.
- **Three ways to transcribe**: Alibaba Cloud Model Studio in the cloud, Qwen3-ASR on your Mac, or Apple speech recognition on your Mac; when the uploader provided subtitles in the video's language, those are used instead.
- **Optional video understanding**: off by default; when on, slides, code, tables, charts and on-screen steps are read and merged into the transcript before writing.
- **Web verification**: the model plans its own searches and reads pages. "Unverified" goes only to outside claims that were searched and contradicted by sources; personal accounts, claims with no results and thin evidence are not marked.
- **Note language**: follow the interface, Chinese or English, regardless of the language spoken in the video.
- **Model Studio key only when needed**: only features that call Alibaba Cloud Model Studio need it; with on-device transcription, a custom organization model, Firecrawl and video understanding off, you can leave it empty.
- **Local-first**: no telemetry; jobs, credentials and logs stay on your Mac, and existing notes are never overwritten or rewritten. What goes to which service is listed in [PRIVACY.md](PRIVACY.md) (Chinese).

## Getting started

Requirements:

- macOS 26 or later (Apple Silicon).
- [Obsidian](https://obsidian.md) installed, with a vault created by Obsidian (an empty folder opened as a vault in Obsidian also works).
- Homebrew, Python 3.13, FFmpeg, and Google Chrome or Chromium: the app lists an install plan for whatever is missing, and you run it in Terminal.

Three steps:

1. Download the `Tidemark.app` ZIP from Releases, unzip it, drag it into Applications, and open it as described in the next section.
2. Follow setup: choose the vault, tick the folders notes may be filed under, install missing dependencies, and enter an Alibaba Cloud Model Studio API key if your settings need one (or configure a custom model and Firecrawl).
3. Copy a video link, press ⌘V in the workbench to feed it to Clawd, and press "Start!". When the draft is ready, confirm it and the note is written into the folder you chose.

## Opening the app after download

The default release workflow has no Apple Developer ID, so releases are **ad-hoc signed and not notarized by Apple**. macOS blocks the first launch:

1. Drag `Tidemark.app` into Applications.
2. Double-click it; when macOS says it cannot be opened, click "Done".
3. Open System Settings → Privacy & Security, scroll to the bottom, and click "Open Anyway".
4. Confirm once more. You only need to do this once.

Later versions are downloaded and installed from Settings → About, without going back to Releases; see [Settings](#settings).

For a local build, set `TIDEMARK_CODE_SIGN_IDENTITY` and `scripts/build_app.zsh` signs with that Developer ID and enables the Hardened Runtime; local builds are not notarized. When the release workflow signs and notarizes is described in [RELEASING.md](RELEASING.md) (Chinese).

## Usage notice

The same notice appears during setup and at the bottom of Settings → General:

- For personal study and research only.
- Only process public videos you have the right to watch.
- Follow each platform’s terms of service and copyright: don’t share downloaded media, and don’t use generated content to infringe anyone’s rights.
- AI organization and web verification can be wrong; check anything important yourself.
- Audio, frames, and text are sent to the services you choose (transcription, the organization model, web search); [PRIVACY.md](PRIVACY.md) describes exactly what is sent.

## Documentation

The project documents are written in Chinese.

| Document | Covers |
|---|---|
| [ARCHITECTURE.md](ARCHITECTURE.md) | Modules, job states, moving notes, indexing and where runtime data lives |
| [PRIVACY.md](PRIVACY.md) | What is stored where and what is sent to whom |
| [SECURITY.md](SECURITY.md) | How credentials and the local service are protected; reporting vulnerabilities |
| [CONTRIBUTING.md](CONTRIBUTING.md) | Verification commands and which document owns what |
| [RELEASING.md](RELEASING.md) | Packaging, signing and publishing |
| [CHANGELOG.md](CHANGELOG.md) | Changes by version |

Use the GitHub issue templates for bugs and ideas; report security problems privately as described in [SECURITY.md](SECURITY.md).

## Details

This section follows the Chinese README; if the two differ, the Chinese README is authoritative. Interface names below are the English interface's labels.

### Setup and the vault

You can use an existing vault, or create an empty folder and open it as a vault in Obsidian first. The app does not fake an `.obsidian` folder. Once the vault is detected, its folders are listed in the same hand-drawn folder tree that "Move to…" uses, and you tick each folder notes may be filed under (parent and child folders are ticked separately; the folder for low-confidence content is chosen in the same tree and stays ticked). The tree shows the first two levels; deeper folders fold behind an arrow after their parent's name and open level by level. A folded arrow shows how many folders lie below, as "ticked/total" when some are unticked. When the current folder in "Move to…" or the chosen low-confidence folder is deeper, its branch opens automatically. An empty vault gets a `待归类` folder only when you confirm setup. Missing dependencies are shown as a fixed install plan that you run yourself in Terminal.

Folders and the optional note index are reconciled by diff when something triggers it: app launch, switching workspace, returning to the foreground, before writing or moving a note, and manual sync. Only the current vault is scanned. Feeding links does not wait for a scan; if reconciliation is still due, it runs in the background after submission. Markdown bodies are not read when nothing changed; additions, edits, moves and deletions made outside the app are picked up on the next trigger. Folder sync is always on; the note index and body excerpts are authorized separately.

### Feeding links and jobs

Links are "fed" to Clawd rather than typed into a field: press ⌘V in the workbench (inside the draft editor it pastes as usual), drag a link or shared text onto Clawd at the bottom, on an empty page or in the sidebar, or copy it and click Clawd. Only links are kept, duplicates are removed, and up to 20 can be fed over several rounds: on the welcome page he holds them overhead; on the jobs page they pile up beside him like papers. Click the count in his bubble or the pile to view links and take one out. "Start!" (⌘↩) in his bubble submits them all; on the welcome page he runs through a four-panel storyboard before the new job's progress page opens. When the list already has jobs, click "+" in the sidebar toolbar or press ⌘N to return to the welcome page. Jobs run in parallel by stage: by default at most 2 downloads, 3 cloud transcriptions, 1 on-device transcription, 2 picture readings and 2 organize-and-verify runs at once. Waiting jobs show "Waiting to download", "Waiting to transcribe", "Waiting for on-device transcription", "Waiting to read the picture" or "Waiting to organize"; a job that has not started downloading can still leave the queue. Jobs that are downloading, transcribing, analyzing or writing can be stopped with "Stop"; a stopped job counts as failed, and "Try Again" keeps the finished steps (while a download is running, the job stops when that download ends). During verification, use "Stop research and generate draft". Downloads retry on brief network failures first; once the audio has been extracted, retrying an interrupted job does not download again.

Single public videos on Douyin, YouTube and Bilibili (including b23.tv short links) are supported; channels, collections, playlists and live streams are not. A video can be at most 60 minutes long and 500 MB. Douyin is always downloaded anonymously through a temporary Chrome with no sign-in data; YouTube and Bilibili use yt-dlp without browser cookies or signed-in sessions, and videos that need sign-in (age-restricted, members-only, private) fail with the reason. When the uploader provided subtitles in the video's language covering at least 30% of its length, they are used and the audio is not transcribed; auto-generated subtitles and danmaku do not count. Bilibili subtitles usually require sign-in, so most Bilibili videos are still transcribed.

### Drafts, writing and moving

When organizing finishes, the draft is shown first. You can switch between reading preview and editing, choose an existing folder, or confirm creating a suggested folder and write; a suggested top-level folder can be created without a parent, and suggested folders already on record are reused. Switching jobs keeps unsaved edits for the current run. A successful job's note can be moved with "Move to…": on the hand-drawn folder map, choose an existing folder, create a suggested one, or add a top-level folder (+ at the top right) or a subfolder (right-click a top-level folder). New folders are created only when you confirm the move, which moves the note this app wrote and keeps its current content; on a name clash the author or video ID is tried as a suffix, and existing files are never overwritten or merged. Other existing notes are never rewritten or moved. "Mark as reviewed" only updates the job record. Links that failed to submit stay in Clawd's pile, each with its reason. Failed jobs can be removed with "Delete Record", which cleans the job's temporary files and removes the record without touching existing notes. Failed records you keep move into history after the local date changes, as successful ones do; history keeps the last five calendar months, and records there can be deleted too. Jobs that need attention can be retried or have their temporary files cleaned (while research is paused, research can also be resumed or the draft generated directly), but their records cannot be deleted.

### Settings

Click the menu bar icon to show or hide the workbench; right-click (or Control-click) it for the menu. Settings is a card floating in the middle of the workbench window, scaled with the window (within limits, always leaving the workbench visible around it) rather than a separate window: ⌘, opens it and pressing it again closes it, and it stays on the same desktop in full screen. The card is an opaque dotted-paper surface over a faint scrim; glass tabs across the top (API Settings / General / Workspace / Local Dependencies / About), and "Done" at the top right, Esc or a click on the scrim return to the workbench. "Settings…" in the menu opens it too.

Settings → API Settings holds, from top to bottom, the Alibaba Cloud Model Studio API key, the organization model and web search, with one "Save" at the bottom. The Model Studio key is needed only by the features that use it: Model Studio cloud transcription, the built-in organization model, Bailian Search and video understanding. If you use none of them (on-device transcription + a custom organization model + Firecrawl + video understanding off), you can leave it empty. Setup recommends entering it so the defaults work right away; you can still finish setup without it, and which settings need it and where to change them is shown below the key and in the workbench, and new links cannot be submitted until that is fixed. With the "Built-in" organization model, organizing, filing and any needed review all use DS Flash (`deepseek-v4-flash-0731`); "Custom" needs the request format, endpoint, API key and model name. Web search is "Bailian Search" (always the same DS Flash, never the custom model) or "Firecrawl" (needs a Firecrawl key). Switching back to "Built-in" or "Bailian Search" and saving deletes the saved custom connection or Firecrawl key; the interface warns before saving. If the built-in model is unavailable on Model Studio, the error suggests configuring a custom model or Firecrawl, or updating the app; a failed connection says why and never switches to another service on its own. "Test Connection" tests only the saved search settings, so save any pending switch or new key first.

Settings → General has language, appearance (light or dark, a gray or black dark base that is hidden in light appearance, and "Transparency" and "Background Blur" window sliders; with the system's Reduce Transparency on, the window is always opaque), the speech-to-text method and video understanding. Without a Model Studio key, choosing cloud transcription or turning on video understanding shows on the spot that a key is needed. The usage notice from setup can be opened again at the bottom of the page.

Settings → Workspace gathers the Obsidian workspace, related notes (two authorizations: the note index and body excerpts), evidence output and note language. "Add Workspace…" shows only the vault choice and its confirmations; to see the full setup, use "Run Setup Again" at the bottom of the Workspace page.

Settings → About shows the current version, the author and the source code address, and handles updates. "Check for Updates" asks this repository's GitHub Releases for a newer version (unnotarized releases marked Pre-release count too). The app never checks on its own; it contacts GitHub only when you click that button. When a check finds a new version, an orange dot appears on the toolbar's Settings button and on the About tab as a reminder that it is not installed yet. "Download and Install" downloads the new version's ZIP and checks the SHA-256 and size GitHub recorded, plus the bundle ID, version and code signature of the app inside, discarding it if anything does not match; it does not install while jobs are queued or running. Once the checks pass, Tidemark stops its background service and quits, replaces the whole app in its current location with the new version and reopens it; if the new version cannot be moved in, the old one stays where it was. The app must be in a folder the current user can write to (such as Applications); if it was opened without being dragged into Applications and macOS runs it from a temporary isolated location, it first asks you to move it into Applications.

### Speech to text

There are three methods; the choice is read when a job starts transcribing:

- **Model Studio Cloud** (default): audio is uploaded to Alibaba Cloud Model Studio and transcribed with `qwen3-asr-flash-filetrans`, billed by audio length.
- **Qwen3-ASR on Mac**: sherpa-onnx runs Qwen3-ASR 0.6B (int8) on this Mac; audio never leaves it. The model is about 880 MB and does not ship with the app: click "Download Model…" in Settings, let Terminal download and check it, then click ↻ next to the model to check again. **If you don't want the download, don't pick this option**; cloud and Apple transcription work without it.
- **Apple on Mac**: macOS's own speech recognition (through the bundled `TidemarkSpeech`); audio never leaves the Mac and no Tidemark model is downloaded. macOS may download speech assets the first time a language is transcribed, and asks for speech recognition permission on first use.

### Video understanding

Video understanding is off by default; when off, no picture is downloaded. Turning it on affects links submitted afterwards: the picture is downloaded at up to 720p (480p for videos over 30 minutes), and after transcription the video is cut into shots on your Mac, with a repeated picture counted once. Up to 60 shot thumbnails, with the transcript of the same moments, are sent to the Model Studio vision model (`qwen3.8-flash`) to skim the whole video. If the picture is only someone talking, it stops there; otherwise up to 8 shots with content are read in full, and up to 4 details are zoomed when needed. On-screen text, code, tables, charts and steps are merged into the transcript by time, and analysis, verification and writing cite them like the transcript. The video is deleted once read. A failure here affects only this step: the note is still written from what was said, the job details show "Picture reading incomplete" with the reason, and retrying does not read the picture again. Tokens used for reading the picture count toward the job's usage.

### Organizing and web verification

Notes are written as articles, not transcripts. The model decides the kind of content (tutorial, explainer, opinion, experience review, list or comparison, news, or mixed) and follows the matching outline, using headings, tables and Mermaid diagrams for structure. Concepts, background and common mistakes go into a nearby "Added context" callout, kept apart from what the video says. Outside claims that the web sources do not support or that they contradict get an "Unverified" callout after their paragraph; personal accounts, claims with no results and thin evidence are not marked. The body keeps only important evidence limits or clear conflicts, and labels the author's opinions and personal accounts. Failed or skipped searches and filing suggestions are handled in the draft view rather than left as to-dos in the final note; deleted body notices are not reinserted on save.

The model drives the search from the original sentences and the evidence, with at most 3 actions per round; pages in the same round are read concurrently. Personal accounts, opinions and experience are usually only attributed. The interface shows what is being verified, the time taken and the number of calls; you can stop searching and generate the draft, and retrying the job afterwards does not resume the search. After repeated rounds with no new evidence the system first asks for a new direction, then wraps up if there is still no progress. If a service failure pauses research, you can resume or generate the draft. Re-verifying an unsaved draft updates the evidence and keeps your edits.

"Record Verification Evidence in Note Properties (evidence)" in Settings → Workspace is on by default. When off, no evidence metadata is written; the source is kept and web verification still runs. Saved notes are not rewritten.

### Note language

"Note Language" in Settings → Workspace can follow the interface (default), or be Chinese or English. It sets the language the note is written in, whatever language the video speaks: an English video gives a Chinese note with the Chinese interface and an English note with the English interface. The language is stored with the job when links are submitted; changing the setting or the interface language later does not affect submitted jobs, and retrying, resuming research and re-verifying a draft all keep the language from submission. In English notes the fixed text the system writes (`## Summary`, the `Key takeaways`, `Added context`, `Unverified` and `Quality warning` callout titles and sentences, the original-title line, and the content type and evidence status in YAML) is English; YAML keys are the same in both languages. Existing folder names and the low-confidence folder stay as they are; suggested new folder names follow the note language.

### Where credentials are stored

API keys are stored in `~/Library/Application Support/io.github.zyiyidev.tidemark/credentials.json` (mode `0600`), not in the Keychain. Deleting the app does not delete this file; after reinstalling, setup fills in the saved Model Studio key (the file has no such entry if you never entered one). To remove them completely, delete the file. What this protects against and why is in [SECURITY.md](SECURITY.md) (Chinese).

## Repository layout

```text
Tidemark/
├── macos/       SwiftUI/AppKit client, system integration and client contract tests
├── backend/     Python worker, product resources and backend tests
├── scripts/     Build, isolated verification, release scanning, notarization and SBOM tools
├── docs/        Screenshots used by the README
├── .github/     CI, signed release workflow and issue templates
└── *.md         Architecture, security, privacy, contributing and release documents
```

The SwiftUI client handles vault setup, credential storage, dependency checks and lifecycle; the local Python worker handles downloading, transcription, optional picture reading, the model pipeline, SQLite and checkpoints. They talk only over loopback HTTP/SSE with a random token.

## Local development

Besides the requirements above, development needs the Swift toolchain required by `swift-tools-version: 6.3` in `macos/Package.swift` (Swift 6.3 or later with the macOS 26 SDK). Run these from the repository root, in order:

```bash
python3.13 -m venv backend/.venv && backend/.venv/bin/pip install -r backend/requirements.lock
```

```bash
scripts/verify.zsh
```

`scripts/verify.zsh` is the full isolated check (temporary directories and fakes only; no real downloads, models, vault, Homebrew, Terminal or browser). It builds and checks `dist/Tidemark.app` (ad-hoc signed by default), so the app is in `dist/` afterwards. Launching it enters your real user environment and is not part of the isolated check. Commands for narrower purposes, such as only building the app, are in [CONTRIBUTING.md](CONTRIBUTING.md); module locations are in [ARCHITECTURE.md](ARCHITECTURE.md), and the release process in [RELEASING.md](RELEASING.md).

## License

[Apache-2.0](LICENSE) covers only this project’s own code and documentation.

This is an independent project, unaffiliated with Anthropic and not endorsed or sponsored by it. The pixel character Clawd in the interface belongs to its rights holder and is excluded from this repository’s Apache-2.0 license.
