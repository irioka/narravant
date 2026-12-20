"""Short casting labels for display names and optional Voice Design hints."""

import re
from typing import Annotated, Literal

from pydantic import AfterValidator, Field

# Only earlier development builds stored category codes. New imports supply the label itself.
_LEGACY_LABELS = {
    "girl": ("少女", "Girl"),
    "boy": ("少年", "Boy"),
    "young_female": ("若い女性", "Young Female"),
    "young_male": ("若い男性", "Young Male"),
    "female": ("女性", "Female"),
    "male": ("男性", "Male"),
    "mature_female": ("中年女性", "Mature Female"),
    "mature_male": ("中年男性", "Mature Male"),
    "older_female": ("高齢女性", "Older Female"),
    "older_male": ("高齢男性", "Older Male"),
}
_LEGACY_HINTS = {"young", "older", "neutral", "child"}

# Reject generic human descriptors while leaving distinctive casting terms open-ended.
_AMBIGUOUS = {
    "若い声", "高齢の声", "年配の声", "老人", "中性的な声", "中性的", "中性",
    "young", "older", "elderly", "young voice", "older voice", "elderly voice",
    "neutral", "neutral voice", "androgynous", "androgynous voice",
}


def _check_label(value: str) -> str:
    if value.casefold() in _AMBIGUOUS:
        raise ValueError("Specify the intended gender of this voice")
    if re.fullmatch(r"[ぁ-ゖァ-ヺー一-鿿々0-9０-９]{1,8}", value) and not value.isdecimal():
        return value
    if re.fullmatch(r"[A-Za-z]+(?:[-'][A-Za-z]+)*(?: [A-Za-z]+(?:[-'][A-Za-z]+)*){0,2}", value):
        return value
    raise ValueError("Use up to 8 Japanese characters or 3 English words")


def _check_stored_label(value: str) -> str:
    return value if value in _LEGACY_LABELS or value in _LEGACY_HINTS else _check_label(value)


_ShortLabel = Annotated[str, Field(min_length=1, max_length=20)]
GeneratedVoiceCast = Annotated[_ShortLabel, AfterValidator(_check_label)]
VoiceCast = Annotated[_ShortLabel, AfterValidator(_check_stored_label)]


VoiceGender = Literal["male", "female"]


_MACHINE = re.compile(
    r"機械|ロボット|人工音声|合成音声|電子音|アンドロイド|サイボーグ|"
    r"\b(?:robot(?:ic)?|mechanical|android|machine|synthetic|cyborg|computerized)\b", re.I
)
_CHILD = re.compile(
    r"少年|少女|男児|女児|男の子|女の子|幼|乳児|赤ちゃん|子供|子ども|こども|小学生|中学生|高校生|"
    r"\b(?:boy|girl|child|kid|baby|infant|toddler|teen(?:ager|age)?|schoolboy|schoolgirl)\b", re.I
)
_MALE = re.compile(r"男|老翁|おじいさん|おじさん|\b(?:male|man|gentleman|grandfather)\b", re.I)
_FEMALE = re.compile(r"女|婦人|老婆|おばあさん|おばさん|\b(?:female|woman|lady|grandmother)\b", re.I)


def _gender(text: str) -> VoiceGender | None:
    male, female = bool(_MALE.search(text)), bool(_FEMALE.search(text))
    if male == female:
        return None
    return "male" if male else "female"


def design_gender(display_name: str, voice: str) -> VoiceGender | None:
    """Describe the base voice, never infer the performer from a child's role."""
    parts = re.split(r"・| - ", display_name, maxsplit=1)
    label = parts[0] if len(parts) == 2 else ""
    if _MACHINE.search(label) or _MACHINE.search(voice):
        return None
    if _CHILD.search(label) or _CHILD.search(voice):
        performer = re.search(
            r"(?:成人|大人)の?[男女]性(?:声優|俳優|役者)?|[男女]性声優|"
            r"\badult (?:male|female|woman|man)\b|\b(?:female|male) (?:voice )?(?:actor|performer)\b",
            voice, re.I,
        )
        return _gender(performer.group()) if performer else None
    return _gender(voice) or _gender(label)


def conflicts_with_cast(prefix: str, voice: str) -> bool:
    """An edited adult base voice may no longer match the original casting."""
    if _CHILD.search(prefix) or _MACHINE.search(prefix):
        return False
    if _MACHINE.search(voice):
        return True
    intended, edited = _gender(prefix), _gender(voice)
    return intended is not None and edited is not None and intended != edited


def display_prefix(cast: VoiceCast, language_code: str) -> str:
    if cast in _LEGACY_HINTS:
        return ""
    japanese = language_code.lower().startswith("ja")
    legacy = _LEGACY_LABELS.get(cast)
    if legacy:
        cast = legacy[0] if japanese else legacy[1]
    return cast + ("・" if japanese else " - ")
