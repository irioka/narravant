# Changelog

All notable changes to this project are documented in this file.

The format is based on [Keep a Changelog](https://keepachangelog.com/en/1.1.0/),
and this project adheres to [Semantic Versioning](https://semver.org/spec/v2.0.0.html).

## [0.12.0]

### Added

- Find text in the current script, move between matches, and replace one or all. Undo and redo restore the selection. The script context menu includes cut, copy, paste and select all in both the web and desktop apps.
- Review which documents use each selected voice, then delete voices from Gemini in the background. You can keep editing, reopen Manage Voices to check progress, or stop before the next deletion.
- Open the English or Japanese guide from Help. The desktop app can also check GitHub Releases for updates on request and link to the release notes and matching download.

### Changed

- New imports give speakers short casting labels. Generated voice names combine the label with vocal qualities. The narrator's voice is chosen to stand apart from the lead. Child roles can use an adult performer, and speaking machines can have a synthetic sound.
- NARRAVANT loads the current project's voice list in the background when you enter or change your Gemini API key. If the key is saved, the list also loads at startup. Opening Manage Voices or Assign refreshes the list. Switching projects preserves the voice assignments in your documents.
- The desktop app now checks the format of your saved data and the minimum app version it requires. This lets 0.12.0 open compatible data saved by a newer release.
- The Valence similarity and emotional arc reanalysis dialogs now use Japanese labels when the interface is set to Japanese.

### Fixed

- Gemini identifies the manuscript language during import. New acting directions and playback use that language, including for short lines. Supplied directions and inline tag names are preserved.
- Opening a document no longer sends repeated requests for voices missing from a complete Gemini list. Voice creation errors give guidance on checking the prompt and handling an uncertain result.

### Desktop compatibility

- If you update directly from 0.11.0 or 0.11.1, you can still open your existing documents in that version after saving them in 0.12.0.
- If 0.11.1 has already updated the format of your saved data, 0.11.0 still cannot start with that data. If you start 0.12.0 with no previous saved data, neither older version can use the data it creates.
- GitHub and itch.io installations under the same OS account can share saved data, including documents, version history and settings.
- Saving a document again in an older version may omit the new casting labels from that revision. Voice assignments are stored separately.

## [0.11.1]

### Fixed

- Playback starts at the selected sentence when a scene line contains a colon. Title page fields are still skipped, and voice previews include dialogue that contains a colon.

### Security

- Update the frontend's development dependency `cross-spawn` to 7.1.2 to address three Dependabot alerts.

## [0.11.0]

### Added

- First desktop edition with a ZIP for Windows 11 x64 and a DMG for macOS on Apple silicon. Both packages include the app and the local Python backend.
- Set the Gemini API key in desktop Settings. The app protects the key with the operating system and supports opening, editing, saving, and exporting local documents without one.
- Desktop file menus, keyboard shortcuts, About and Settings dialogs, and local logs with configurable retention and rotation. The main window opens centered at up to 1600 × 960 logical pixels and fits the available screen area.

### Changed

- The desktop app saves documents and settings in a separate folder for each OS user. Transfer individual documents from the web version with Native JSON v2. Use `make run` to start the web version.

### Fixed

- Renaming a document updates its suggested Export filenames immediately. A repeated submit from the title editor can no longer produce an erroneous conflict message.

## [0.10.0] - 2026-12-03

### Changed

- The SQLite database format has changed. Each saved revision now stores the script text, analysis, voice assignments, and pronunciation dictionary in the database. Earlier versions stored this data in separate JSON files.
- Transfer individual analyzed works by exporting Native JSON v2 in the old app, then importing and saving in this release. History, the local Voice registry and settings stay in the old environment. For a v1 file, import it in 0.9.0 and export it again as v2.

### Fixed

- Prose imports now reuse character information from the source. Missing character cards and spelling differences in the scene outline no longer force a second planning request when the cast can be recovered from the source events.

## [0.9.0] - 2026-11-29

### Added

- Set an estimated playback limit before importing a novel or screenplay. The Import dialog accepts a single dropped file, and Native JSON restores the existing work without rewriting it.
- Give optional Import instructions to emphasize, retain, omit, or adapt source material. Edit the resulting draft before saving.
- Generate a shortened edition with an estimated playback limit and optional instructions.
- Show the estimated playback time and any reasons the limit could not be met or assessed in the completed generation dialog.

### Changed

- When an Import has instructions, performance review can use consecutive lines preserved from the source to interpret a character's delivery.
- Run independent scene consistency checks and performance reviews concurrently in pairs. Use a lighter first analysis for qualifying short scripts with the configured model.
- Configure operation-specific settings under `gemini.operation_settings` and shared limits under `gemini.shared_limits` in `backend/config.yaml`.

## [0.8.1] - 2026-11-16

### Added

- Support `gemini-4-hydrogen` and `gemini-4-carbon`, as well as `XHIGH` thinking effort, with per-operation `model` and `thinking_level` overrides under `gemini.operation_settings` in `backend/config.yaml`.

### Changed

- Move `gemini.model` and `gemini.tts_model` selection from `.env` (`GEMINI_MODEL` and `GEMINI_TTS_MODEL`) to `backend/config.yaml`, keeping `GEMINI_API_KEY` in `.env`.
- Use the Google Gen AI SDK `client.voices` methods (`v1alpha` `voices` endpoint) for Voice Design creation, listing, and deletion.
- Update backend and frontend packages (including `google-genai`, FastAPI, Pydantic, React, Vite, Vitest, TypeScript, and transitive dependencies) to their latest compatible versions.

### Fixed

- Refresh the document list immediately after deleting a document while preserving its current sort order, and log document deletions.
- Increase the output token budget for pronunciation dictionary generation to prevent `MAX_TOKENS` truncation on longer works.
- Enforce kanji word boundaries when resolving and consolidating pronunciation entries so standalone kanji words are promoted to the dictionary without matching inside unrelated kanji compounds.

## [0.8.0] - 2026-11-15

### Added

- Maintain a Pronunciation Dictionary per document with editable Japanese kana, English letter spelling, and English respelling. Save it with the work and use applied changes for playback before saving.
- Generate initial pronunciation entries during non-Native import or regenerate them explicitly. Preserve existing entries, use a unique most frequent reading as the common pronunciation, and annotate less frequent readings in the script.
- Override an individual occurrence with `{{word|pronunciation}}`; an empty pronunciation suppresses its document-wide entry.
- Apply confirmed pronunciations only to the TTS request copy, preserving the original script, saved content, playback positions, and acting directions. Pronunciation and intonation improvements are not guaranteed.

### Changed

- Export works as Native JSON v2, including pronunciation dictionaries, instead of v1. Accept both v1 and v2 on import; v1 works start with an empty dictionary.

## [0.7.0] - 2026-11-06

### Added

- Open Manage Voices from the title bar, including before selecting a document, and preview assignment candidates with the current Check text.
- Name new voices from their permanent traits while giving the naming model existing Voice names to avoid. Keep a final reservation check across concurrent creations. Use the Gemini-returned display name when showing created voices.
- Adjust scene, speaker-change, and narrator-sentence intervals for the next Play. Defaults come from the server; overrides last only while the document is open.
- Show assigned Voice names or an unassigned label beside character names and in character editors, including immediately after Generate or Assign. Show a loading indicator while names are being retrieved.

### Changed

- Center the application title and version, place language controls between the title and Manage Voices, and localize the management tooltip.
- Use Gemini display names as the source of truth. Show names read-only in Manage Voices and identify unnamed voices by ID.
- Accept legacy voice-creation `display_name` input for compatibility, while using the server-generated name for new voices. Creation responses optionally include the final `display_name`; existing voices are not renamed.
- Do not automatically repeat voice creation when the previous creation result is unknown.

## [0.6.1] - 2026-11-05

### Security

- Update PDF parsing, certificate, and ASN.1 dependencies to address security advisories.
- Keep shared shadcn styles locally and remove the CLI dependency, eliminating vulnerable deepmerge and systeminformation packages.

### Fixed

- Complete imports when a scene's additional performance directions remain invalid after two attempts, preserving the verified script and valid directions from other scenes.
- Log fixed performance-review rejection reasons without manuscript text or provider response details.
- Start the workbench columns at 30% / 40% / 30% and show adjacent panel percentages beside the active divider while resizing.

## [0.6.0] - 2026-11-04

### Added

- Keep long imports running while you close the progress dialog and edit, save, generate voices, or play another work.
- Return to progress or an unapplied result from the Import icon. Open completed results when ready, with confirmation before replacing unsaved edits or stopping playback.
- Close progress without cancelling, confirm cancellation separately, and reconnect interrupted progress without starting the import again.

### Fixed

- Show completed imports at 100% and retain the elapsed time from start to completion or cancellation, including when the dialog is closed and reopened.
- Localize document Import titles, progress labels, and tooltips consistently, including Japanese import/export labels.
- Remove duplicate status text and transient progress counters that caused the Import dialog to flicker.
- Keep cancellation and import completion consistent, including cancellation before the worker starts.
- Keep other document requests responsive while validating import input.
- Repair unsupported inline tags in adapted scenes within the existing retry limit, then remove remaining unsupported tags and continue only when dialogue and structure remain valid.
- Bound queued playback audio and pace synthesis with actual playback to prevent unbounded audio-buffer growth during long works. Release streams on stop and report unexpected disconnections.
- Measure playback lookahead by audio duration so small packets do not exhaust the buffer window prematurely. Add separate diagnostics for audio waits and browser callback delays.
- Reduce repeated rendering and script-layout work while tracking playback in long documents.
- Split initial script measurements into short tasks and defer rendering of closed character details.
- Retry each failed speaker once during batch voice generation, continue with remaining speakers, and show generated and failed speakers in a results dialog.
- Request whole-work analysis as JSON from the first attempt, preserve retries for content corrections, and report specific validation failures.
- Repair empty speaker cues using the rejected scene, preserve valid dialogue when removing unsupported tag lines, and reject revisions that leave a scene without speech.
- Retry invalid adaptation plans within a configurable limit, retaining source-reference checks and showing specific plan failure reasons and attempt counts.

## [0.5.2] - 2026-10-29

### Fixed

- Deliver successful imports reliably when processing and progress requests use separate task managers, avoiding a false server-restart error.
- Show specific import failure reasons, affected scenes, retry counts, and issue types in English and Japanese.
- Preserve adapted scenes with only minor issues when the revision budget is exhausted, while continuing to reject unresolved major issues.
- Use remaining scene attempts to repair invalid headings, structure, or output language during revision.

### Changed

- Count the initial attempt in every `*_max_attempts` setting. Default to two attempts for longer operations and three for short structured-response checks, with the shared convention documented in English in `backend/config.yaml`.
- Express the long-script continuation limit as nine total attempts, preserving its previous capacity.

## [0.5.1] - 2026-10-27

### Fixed

- Update vulnerable PDF, HTTP, frontend, and development dependencies, and remove the unused PyJWT dependency.
- Return a normal import validation error when the PDF parser rejects an excessive resource limit.

## [0.5.0] - 2026-10-27

### Added

- Review completed imported scripts in the context of the whole story, adding source-grounded acting directions and inline cues while preserving spoken text, speakers, and scene order.
- Set a temporary narrator delivery beside Scene number for saved documents and unsaved imports. Local directions take precedence; the setting is not saved or applied to character dialogue.
- Configure additional silence between narration sentences with `playback.narrator_sentence_pause_duration_ms` (1000 ms by default; 0 disables it).

### Changed

- Prefer short acting intentions and let TTS choose their acoustic realization, while respecting explicit source directions. Support all 40 recommended inline tag spellings with shared validation and usage guidance.
- Support delivery changes within the same speaker's turn without adding a speaker-change pause.
- Apply the scene pause after a spoken Scene Heading without adding a speaker-change pause. Starting at a heading speaks it immediately, then pauses before the following speech.
- Keep the current speaker and position visible during pauses. Disable narrator delivery input and Clear while audio is being prepared or played.

### Fixed

- Preserve speech notes and source positions when inserting performance directions or splitting turns, and avoid duplicate pauses and speaker cues.
- Stop performance review when cancelled or its deadline is reached, and reject invalid targets, offsets, tags, or text-changing edits.

## [0.4.0] - 2026-10-25

### Added

- Ground voice descriptions in character details from original novels and scripts during import, including details omitted by script normalization.
- Generate English and Japanese voice profiles with separate voice qualities and default delivery. Add source-appropriate candidates for school-age and younger characters, early-speaking infants, and elderly characters.

### Changed

- Apply assigned voices' default delivery to previews and playback, with directions for the current line taking precedence over default pace, pauses, and emotion.
- Select multiple created voices with checkboxes, review their usages together, and delete them after confirmation. Stop on failure and retain the undeleted selections.
- Keep Character and Narrator voice assignments provisional until OK. Cancel or Close discards the changes and deletes voices generated in that dialog; generating again or assigning an existing voice first removes the unused temporary voice. Preserve pre-existing voices.
- Share the configurable `gemini.safety_threshold` in `backend/config.yaml` across script generation, analysis, and TTS GenerateContent requests. The current value is `BLOCK_NONE`; the Voice Design endpoint has no corresponding setting.

### Fixed

- Preserve offered source anchors with the same start and different ends across overlapping Import windows.
- Log individual voice lookups that return 404 at DEBUG level, while retaining warnings for list failures and permission errors.

## [0.3.3] - 2026-10-23

### Fixed

- Keep Voice Design descriptions, model, and language unchanged after a rejection. Retry only explicit temporary service failures with the same payload; do not retry timeouts or connection failures automatically.
- Show safe failure reasons and next steps in English and Japanese for individual and batch voice creation, including unsaved imports. Preserve existing and completed assignments, and retain quota and temporary-outage handling when API error context is null.

## [0.3.2] - 2026-10-21

### Fixed

- Allow Native JSON export after renaming a document. Normalize the exported Fountain title to match the document title so the result can be imported again.
- Keep the document list mounted while another document loads, preserving its scroll position and panel sizes.
- Limit scheduled Web Audio source nodes and highlight timers during long playback, replenishing them as audio finishes to prevent growing scheduling load and playback noise.

## [0.3.1] - 2026-10-21

### Added

- Add a configurable pause at speaker changes and between a spoken Scene Heading and the following speech, including narration using the same voice. The default is one second via `playback.speaker_change_pause_duration_ms` in `backend/config.yaml`; set it to zero to disable it. Other sentence boundaries and consecutive turns by the same speaker add no pause, and scene transitions keep their existing pause without adding another.
- Support Gemini 4 Argon for analysis and adaptation alongside Gemini 3.8 Flash. Select the model with `GEMINI_MODEL`; configure its output budget and timeouts in `backend/config.yaml` under `gemini.model_overrides`. Update the Google Gen AI SDK for Argon compatibility.

### Fixed

- Retry malformed or incorrectly grounded scene-verification responses within the configured attempt limit and processing deadline. Log the scene number and validation reason without source text; continue rejecting invalid evidence if attempts are exhausted.
- Allow explicitly identified non-story text windows during import while continuing to reject unexplained empty results, invalid source references, and documents without any narrative events.

## [0.3.0] - 2026-10-19

### Added

- Generate audiobook scripts with narration, character dialogue, and acting directions. For novel adaptations, scene planning and writing consider source events, character states, foreshadowing, and relevant earlier scenes.
- Automatically generate suitable acting directions for Gemini 3.8 Flash TTS's style field and inline tags for pauses and human vocal delivery.
- Check the first draft against the original source and revise affected scenes within a shared one-revision limit, then update the analysis.
- Repair combined speaker cues by rewriting only the affected passages using the original source, while preserving surrounding text.

### Changed

- Remove added fixed silence between sentences and utterances within a scene, while retaining sentence-sized TTS requests, playback from the first PCM samples, and scene-transition pauses.
- Keep persistent voice traits separate from utterance-specific acting directions and reuse assigned voices across short turns.
- Use MEDIUM thinking effort for Gemini text generation and analysis.
- Document overlapping custom voices as unsupported. Preserve existing listener and pipe notation, and reject affected playback before sending a Gemini request.

### Fixed

- Schedule received PCM buffers on the audio clock to prevent gaps caused by waiting for JavaScript end events. Stop all scheduled audio when playback is stopped.
- Scroll spoken text into view using its wrapped display position, preserve the source position when resuming within an utterance, and avoid repeated scrolling within the same utterance.
- Start unsaved or edited scripts at the cursor's sentence, including later sentences within the same utterance.
- Preserve PCM16 samples split across chunks, avoid duplicate buffer submission, and handle English abbreviations when locating a playback sentence.
- Strengthen instructions for planning labels and character names, reject generated tag-only utterances, and pass validation reasons into existing retries.
- Prevent import validation exceptions from exposing original source material or intermediate plans in logs.

### Notes

- Original source material and intermediate plans remain in memory only during import. Saved documents, Native JSON, voice assignments, and public API/event payloads retain their existing field shapes.

## [0.2.0] - 2026-10-16

### Added

- Manage created voices across documents, including assignment, usage lookup, expiry display, and deletion.
- Validate custom voice availability before saved and draft playback and preview.

## [0.1.4] - 2026-10-15

### Fixed

- Use unsaved script edits and voice assignments for playback of existing documents, so newly generated voices work before Save.

## [0.1.3] - 2026-10-05

### Added

- Allow resizing and restoring the document list's Version and Saved at columns.
- Add and remove Characters while keeping turning point records and unrelated arc series intact.
- Read Scene Headings with the narrator voice, omitting location prefixes and scene numbers.
- Show a loading indicator while waiting for the first playback audio.
- Split long TTS utterances into sentence-sized requests and add a configurable one-second pause between same-scene segments and utterances.

### Fixed

- Preserve analysis history when character names are absent from the current script or Characters list.
- Use Fountain speakers as the source for Emotional Arc reanalysis and add missing speaker profiles when applying results.
- Reanalyze the current unsaved script, including Import drafts, and save script and arc changes together.
- Allow another Import before saving and disable Delete for unsaved Native JSON drafts.
- Keep document-list resize handles moving in the drag direction.
- Allow backend packaging and startup without a backend-specific README.

## [0.1.2] - 2026-10-04

### Fixed

- Keep the source language throughout AI import and reject clearly mismatched narration or analysis, including short descriptive sentences.
- Validate generated speaker cues before analysis to prevent action descriptions from becoming character names, while retaining valid names and CONT'D speaker identity.
- Request freshly worded prose adaptations and reinforce that instruction within existing retries after RECITATION, without accepting blocked output.
- Regenerate scenes with empty or malformed speaker cues within the existing shared scene budget, and report safe scene and line positions on failure.

### Changed

- Simplify the English/Japanese UI language-switch explanation in Basic Usage.

## [0.1.1] - 2026-10-01

### Fixed

- Restore scene navigation and audiobook playback immediately after Import, using the current unsaved script and generated voice assignments without saving a document first.
- Recreate closed audio output when restarting playback and prepare playback when the Play button is pressed.
- Match narrator voices across English and Japanese speaker names, and reconcile character cues with parenthesized aliases.
- Remove the duplicate narrator name from the Characters pane.

## [0.1.0]

The first release: turn a single work into an audiobook you can play back in real time.

### Added

- Generate an audiobook script in Fountain format (narration and dialogue) from an uploaded novel or screenplay (`.txt`, `.pdf`, `.fountain`, `.fdx`, or Native JSON).
- Generate and keep a synopsis, five turning points, and an emotional arc from the uploaded work.
- Generate voice traits for the narrator and each character, create voices with Gemini, and assign them per speaker.
- Real-time playback that synthesizes each utterance in script order with Gemini TTS and streams it over WebSocket. Generated audio is not stored and is regenerated on each playback.
- Utterance-level generation with resume from the point of failure, so works with more than two speakers play in the correct order.
- Local-first storage for scripts, voice traits, voice assignments, and analysis, with Export and re-import via Native JSON.
- Script editor with a reading player: scene-number input jumps the cursor, playback starts from the current paragraph, and the editor is read-only during playback while highlighting and auto-scrolling to the spoken text.
- Bilingual UI (English / Japanese) that translates interface text only.
- Configurable TTS retry count and inter-scene silence via `backend/config.yaml` (`playback` section).
- MIT License.

### Notes

- Gemini API keys are read from `.env` (`GEMINI_API_KEY` required). Calling the Gemini APIs incurs billable usage; there is no in-app cost estimator.
- Background music and sound effects are not supported.
