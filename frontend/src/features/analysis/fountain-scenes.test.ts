import { describe, expect, it } from 'vitest'

import { countSceneHeadings, createUtteranceRangeLookup, firstUtteranceLine, hasSceneHeadings, narratorSpeakerName, playbackSourceAtPosition, playbackStartAtOffset, sceneHeadingRange, spokenCharacterNames, utteranceRange } from './fountain-scenes'

const NARRATOR = 'ナレーター'

it('keeps pronunciation metadata out of voice previews and listener reactions', () => {
  const source = 'INT. ROOM - DAY #1#\n\n@Alice\n[[listener:Bob]]\nCheck {{API|A P I}}. |Yes.|'
  expect(firstUtteranceLine(source, 'Alice', NARRATOR)).toBe('Check API.')
  expect(firstUtteranceLine(source, 'Bob', NARRATOR)).toBe('Yes.')
  expect(spokenCharacterNames(source)).toEqual(['Alice', 'Bob'])
  const withoutReaction = source.replace('Check {{API|A P I}}. |Yes.|', '{{API|A P I}} and {{NASA|NAS-uh}}.')
  expect(spokenCharacterNames(withoutReaction)).toEqual(['Alice'])
  expect(firstUtteranceLine(withoutReaction, 'Bob', NARRATOR)).toBe('')
})

it('preserves the source offset and complete notation when resuming an annotated sentence', () => {
  const source = 'INT. ROOM - DAY #1#\n\n@ナレーター\n最初の文。😀{{人気|ひとけ}}のない道。'
  const start = source.indexOf('😀')
  const position = playbackStartAtOffset(source, source.indexOf('ひとけ') + 1)!
  expect(position).toEqual({ sceneNumber: 1, utteranceIndex: 1, sourceOffset: start })
  expect(playbackSourceAtPosition(source, position)).toContain('😀{{人気|ひとけ}}のない道。')
})

it('本文単位の発話位置indexは場面・話者・再開位置を変えず、次の本文へ持ち越さない', () => {
  const source = 'INT. ROOM - DAY #1#\r\n\r\n@ナレーター\r\n前の文です。再開対象です。\r\n\r\n@子供\r\n<whispers>次の台詞です。\r\n\r\nEXT. ROAD - NIGHT #3#\r\n\r\n@子供\r\n最後の台詞です。'
  const lookup = createUtteranceRangeLookup(source)
  for (const scene of [1, 2, 3]) {
    for (const utterance of [0, 1, 2, 3]) {
      for (const offset of [undefined, 0, source.indexOf('再開対象'), source.indexOf('最後'), source.length]) {
        expect(lookup(scene, utterance, offset)).toEqual(utteranceRange(source, scene, utterance, offset))
      }
    }
  }
  const changed = 'INT. NEW - DAY #1#\n\n@Narrator\nNew synthetic text.'
  const changedLookup = createUtteranceRangeLookup(changed)
  const range = changedLookup(1, 1)!
  expect(changed.slice(range.start, range.end)).toBe('New synthetic text.')
  expect(changedLookup(3, 0)).toBeUndefined()
})

it('文途中から再開した表示範囲は、発音しない前半へ戻さない', () => {
  const source = 'INT. ROOM - DAY #1#\n\n@ナレーター\n前の文です。再開対象です。\n\n@子供\n次の台詞です。'
  const start = source.indexOf('再開対象')
  const full = utteranceRange(source, 1, 1)!
  expect(utteranceRange(source, 1, 1, start)).toEqual({ start, end: full.end })
  // 次話者や別発話には再開位置を持ち越さない。
  expect(utteranceRange(source, 1, 2, start)).toEqual(utteranceRange(source, 1, 2))
})

describe('narrator speaker identity', () => {
  it.each(['Narrator', 'NARRATOR', 'ナレーター'])('明示された %s を本文の文字種より優先する', (speaker) => {
    const source = `Title: 日本語のタイトル\n\nINT. ROOM - DAY\n\n@${speaker}\nHello.`
    expect(narratorSpeakerName(source)).toBe(speaker)
    expect(firstUtteranceLine(source, 'ナレーター', 'ナレーター')).toBe('ROOM - DAY')
  })
})

const FOUNTAIN = [
  'Title: 走れメロス',
  '',
  'EXT. シラクスの市街 - 昼 #1#',
  '',
  '南欧の陽光が降り注ぐ街並み。異様な静けさが漂う。',
  '',
  '@メロス',
  '何かがおかしい。まるで町全体が死に絶えたかのようだ。',
  '',
  '@ディオニス',
  'この短刀で何をする気だったのか。言え。',
].join('\n')

describe('Fountain scene headings', () => {
  it('canonical scene heading prefixesを大文字小文字を問わずCRLFでも数える', () => {
    const source = 'int. ROOM - DAY #1#\r\nEXT. ROAD - NIGHT #2#\r\nEST. CITY - DAY #3#\r\nINT./EXT. CAR - DAY #4#\r\nINT/EXT HOUSE - DAY #5#\r\nI/E. TRAIN - DAY #6#'
    expect(countSceneHeadings(source)).toBe(6)
    expect(hasSceneHeadings(source)).toBe(true)
  })

  it('台詞・ト書きをシーン見出しとして誤認しない', () => {
    const source = '@INT. ACTOR\nThe INT. appears in dialogue.\n!EXT. forced action\nTHE EXTERIOR is quiet.'
    expect(countSceneHeadings(source)).toBe(0)
    expect(hasSceneHeadings(source)).toBe(false)
  })
})

describe('firstUtteranceLine', () => {
  it.each([
    'argh', 'breath', 'heavy breath', 'exhales', 'cackle', 'cheer', 'chuckle', 'chuckles', 'cough',
    'cry', 'gasp', 'giggle', 'groan', 'growl', 'grunt', 'grr', 'hiss', 'laugh', 'laughter', 'moan',
    'pant', 'pff', 'phew', 'scream', 'shout', 'shriek', 'sigh', 'sighs', 'sneeze', 'snicker', 'snort',
    'sob', 'throat-clearing', 'tsk', 'whimper', 'whispers', 'whispering', 'yawn', 'short pause', 'long pause',
  ])('公式の局所タグ <%s> を試聴本文へ出さず、原稿内の位置は保持する', (tag) => {
    const source = ['INT. ROOM - DAY #1#', '', '@ミナ', `<${tag}>こんにちは。`].join('\n')
    expect(firstUtteranceLine(source, 'ミナ', NARRATOR)).toBe('こんにちは。')
    const range = utteranceRange(source, 1, 1)!
    expect(source.slice(range.start, range.end)).toBe(`<${tag}>こんにちは。`)
  })

  it('話者の最初の台詞の一文を返す', () => {
    expect(firstUtteranceLine(FOUNTAIN, 'メロス', NARRATOR)).toBe('何かがおかしい。')
    expect(firstUtteranceLine(FOUNTAIN, 'ディオニス', NARRATOR)).toBe('この短刀で何をする気だったのか。')
  })

  it('タイトル情報の後にあるコロン付きの台詞を話者の発話として扱う', () => {
    const source = 'Title: Synthetic test\nAuthor: Test author\n\nINT. ROOM - DAY #1#\n\n@MAYA\nWarning: The door is open.'
    expect(spokenCharacterNames(source)).toEqual(['MAYA'])
    expect(firstUtteranceLine(source, 'MAYA', NARRATOR)).toBe('Warning: The door is open.')
    expect(firstUtteranceLine(source, NARRATOR, NARRATOR)).toBe('ROOM - DAY')
  })

  it('ナレーターは区分と番号を除いたシーン見出しを先に返す', () => {
    expect(firstUtteranceLine(FOUNTAIN, NARRATOR, NARRATOR)).toBe('シラクスの市街 - 昼')
  })

  it('話者 cue 後の演技指示を飛ばして最初のセリフを返す', () => {
    const withDirection = [
      'INT. ROOM - DAY',
      '',
      '@メロス',
      '(不安げに、早口で)',
      '何かがおかしい。',
    ].join('\n')

    expect(firstUtteranceLine(withDirection, 'メロス', NARRATOR)).toBe('何かがおかしい。')
  })

  it('全角括弧の演技指示と空行を飛ばしてセリフまで返す', () => {
    const withJapaneseDirection = [
      'INT. ROOM - DAY',
      '',
      '@メロス',
      '',
      '（青ざめ、銃を下ろす）',
      '',
      'ここはどこの山だ。',
    ].join('\n')

    expect(firstUtteranceLine(withJapaneseDirection, 'メロス', NARRATOR)).toBe('ここはどこの山だ。')
  })

  it('該当話者がいなければ空文字を返す', () => {
    expect(firstUtteranceLine(FOUNTAIN, '存在しない話者', NARRATOR)).toBe('')
  })
})

describe('playback source ranges', () => {
  const source = [
    'Title: 位置',
    '',
    'INT. ROOM - DAY #1#',
    '',
    'Narration.',
    '',
    '@専門の猟師',
    '（低い声で）',
    '',
    'ここは危険だ。',
    '',
    '@通行人',
    '逃げて！',
  ].join('\n')

  it.each(['\n', '\r\n'])('途中の括弧から後続セリフの位置・再開を分ける %j', (newline) => {
    const source = ['INT. ROOM - DAY #1#', '', '@ミナ', '(不安を抑えて)', '待って😀。', '（ほっとして）', '来るのね。', ''].join(newline)
    const first = utteranceRange(source, 1, 1)!
    const second = utteranceRange(source, 1, 2)!
    expect(source.slice(first.start, first.end)).toBe('待って😀。')
    expect(source.slice(second.start, second.end)).toBe('来るのね。')
    expect(playbackStartAtOffset(source, source.indexOf('来る'))).toEqual({ sceneNumber: 1, utteranceIndex: 2 })
  })

  it('returns the spoken scene heading and ordered utterance ranges', () => {
    expect(source.slice(...Object.values(sceneHeadingRange(source, 1)!))).toBe('INT. ROOM - DAY #1#')
    expect(source.slice(...Object.values(utteranceRange(source, 1, 0)!))).toBe('ROOM - DAY')
    expect(source.slice(...Object.values(utteranceRange(source, 1, 1)!))).toBe('Narration.')
    expect(source.slice(...Object.values(utteranceRange(source, 1, 2)!))).toBe('ここは危険だ。')
    expect(source.slice(...Object.values(utteranceRange(source, 1, 3)!))).toBe('逃げて！')
  })

  it('collects every spoken non-narrator cue', () => {
    expect(spokenCharacterNames(source)).toEqual(['専門の猟師', '通行人'])
  })

  it('keeps a full-width parenthetical alias in the cue name (matches backend parser)', () => {
    // The backend FountainParser strips only ASCII parentheses, so the speaker
    // name on utterances and character profiles is "専門の猟師（案内人）". The
    // frontend must agree, otherwise the voice UI synthesizes a duplicate,
    // empty "専門の猟師" alongside the real profile.
    const aliased = ['Title: 別名', '', 'INT. 森 - 昼 #1#', '', '@専門の猟師（案内人）', 'ここは危険だ。'].join('\n')
    expect(spokenCharacterNames(aliased)).toEqual(['専門の猟師（案内人）'])
  })

  it('maps a cursor inside a paragraph to that paragraph playback start', () => {
    const cursor = source.indexOf('危険') + 1
    expect(playbackStartAtOffset(source, cursor)).toEqual({ sceneNumber: 1, utteranceIndex: 2 })
  })

  it('英語の非終端略記をカーソルの文境界にしない', () => {
    const text = 'INT. ROOM - DAY #1#\n\n@Narrator\nDr. Smith waited. Next sentence.\n'
    const position = playbackStartAtOffset(text, text.indexOf('Smith') + 1)!
    expect(position).toEqual({ sceneNumber: 1, utteranceIndex: 1 })
    expect(playbackSourceAtPosition(text, position)).toBe(text)
    const next = playbackStartAtOffset(text, text.indexOf('Next') + 1)!
    expect(playbackSourceAtPosition(text, next)).toContain('@Narrator\nNext sentence.')
  })

  it('2文目の先頭・途中からの再生位置を、同じ発話 index の2文目先頭へ対応させる', () => {
    const source = [
      'INT. ROOM - DAY #1#',
      '',
      '@ナレーター',
      '雨の匂いがした。',
      '窓辺に小さな傘が置かれていた。',
    ].join('\n')
    const secondSentenceStart = source.indexOf('窓辺')
    const afterFirstSentence = playbackStartAtOffset(
      source,
      source.indexOf('雨の匂いがした。') + '雨の匂いがした。'.length,
    )!

    const fromSentenceStart = playbackStartAtOffset(source, secondSentenceStart)!
    const fromSentenceMiddle = playbackStartAtOffset(source, secondSentenceStart + 2)!

    expect(fromSentenceStart).toEqual({ sceneNumber: 1, utteranceIndex: 1, sourceOffset: secondSentenceStart })
    expect(fromSentenceMiddle).toEqual(fromSentenceStart)
    expect(afterFirstSentence).toEqual(fromSentenceStart)
    expect(playbackSourceAtPosition(source, fromSentenceMiddle)).toBe([
      'INT. ROOM - DAY #1#',
      '',
      '@ナレーター',
      '窓辺に小さな傘が置かれていた。',
    ].join('\n'))
    expect(playbackStartAtOffset(playbackSourceAtPosition(source, fromSentenceMiddle), secondSentenceStart))
      .toEqual({ sceneNumber: 1, utteranceIndex: 1 })
  })

  it('maps a cursor in a heading or blank line to the next utterance', () => {
    const headingCursor = source.indexOf('INT. ROOM')
    expect(playbackStartAtOffset(source, headingCursor)).toEqual({ sceneNumber: 1, utteranceIndex: 0 })
  })

  it('CONT\'D cues collapse to single character and preserve speech and preview', () => {
    const contdSource = [
      'INT. CABIN - DAY #1#',
      '',
      '@MAYA',
      '(quietly)',
      'First line of speech.',
      '',
      '@MAYA (CONT\'D)',
      'Second line of speech.',
    ].join('\n')
    expect(spokenCharacterNames(contdSource)).toEqual(['MAYA'])
    expect(firstUtteranceLine(contdSource, 'MAYA', NARRATOR)).toBe('First line of speech.')
  })

  it('maps a listener reaction to the existing utterance and includes its speaker in previews', () => {
    const source = [
      'INT. 山道 - 夜 #1#',
      '',
      '@旅人',
      '[[listener:案内人]]',
      'この道で |うん| 間違いない？<short pause>',
    ].join('\n')
    const spokenLine = 'この道で |うん| 間違いない？<short pause>'

    expect(spokenCharacterNames(source)).toEqual(['旅人', '案内人'])
    expect(firstUtteranceLine(source, '旅人', NARRATOR)).toBe('この道で 間違いない？')
    expect(firstUtteranceLine(source, '案内人', NARRATOR)).toBe('うん')
    expect(source.slice(...Object.values(utteranceRange(source, 1, 1)!))).toBe(spokenLine)
    expect(playbackStartAtOffset(source, source.indexOf('うん'))).toEqual({ sceneNumber: 1, utteranceIndex: 1 })
  })

  it.each([1, 2])('resolves a listener alias even when the existing cue occurs %i times', (cueCount) => {
    const source = [
      'INT. 山道 - 夜 #1#',
      '',
      '@旅人',
      '[[listener:専門の猟師]]',
      '危険なのか |そうだ|',
      '',
      '@専門の猟師（案内人）',
      'こちらへ。',
    ].join('\n')

    const repeatedSource = source + '\n\n@専門の猟師（案内人）\n別の合成台詞。'.repeat(cueCount - 1)
    expect(spokenCharacterNames(repeatedSource)).toEqual(['旅人', '専門の猟師（案内人）'])
    expect(firstUtteranceLine(repeatedSource, '専門の猟師（案内人）', NARRATOR)).toBe('そうだ')
  })
})
