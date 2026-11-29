"""Fixed silence boundaries shared by playback and duration estimation."""

from dataclasses import dataclass, field

from narravant.core.fountain import NARRATOR_SPEAKERS, normalize_speaker_name


def _timing_speaker(speaker: str) -> str:
    normalized = normalize_speaker_name(speaker)
    return NARRATOR_SPEAKERS[0] if normalized in NARRATOR_SPEAKERS else normalized


@dataclass
class PlaybackTimingCursor:
    scene_pause_ms: int
    speaker_change_pause_ms: int
    narrator_sentence_pause_ms: int
    _previous_scene: int | None = field(init=False, default=None)
    _previous_speaker: str | None = field(init=False, default=None)
    _previous_was_heading: bool = field(init=False, default=False)
    _previous_was_narrator: bool = field(init=False, default=False)
    _previous_sentence_end: bool = field(init=False, default=False)

    def start_utterance(self, scene_number: int) -> int | None:
        if self._previous_scene is not None and scene_number != self._previous_scene:
            self._previous_speaker = None
            self._previous_was_heading = False
            return self.scene_pause_ms
        return None

    def before_segment(self, speaker: str, is_narrator: bool, is_heading: bool) -> int | None:
        if self._previous_speaker is None or self._previous_was_heading:
            return None
        if _timing_speaker(speaker) != self._previous_speaker:
            return self.speaker_change_pause_ms or None
        if self._previous_was_narrator and is_narrator and not is_heading and self._previous_sentence_end:
            return self.narrator_sentence_pause_ms or None
        return None

    def end_segment(self, speaker: str, is_narrator: bool, sentence_end: bool) -> None:
        self._previous_speaker = _timing_speaker(speaker)
        self._previous_was_narrator = is_narrator
        self._previous_sentence_end = sentence_end
        self._previous_was_heading = False

    def end_utterance(self, scene_number: int, is_heading: bool) -> int | None:
        self._previous_scene = scene_number
        self._previous_was_heading = is_heading
        return self.scene_pause_ms if is_heading else None
