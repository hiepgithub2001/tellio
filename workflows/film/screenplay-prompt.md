# Screenplay authoring instructions

Use the source chapter and recurring character, location and voice references to write the episode JSON for Tellio.
Keep the visual descriptions, motion and generation instructions in English. Write character dialogue, thoughts and
narration in Vietnamese. For a character's line, supply its Mandarin equivalent in `dialogue_zh`.

- Every scene must have speaking, thinking or narration. Every individual shot must also contain one of these forms
  of voice. Never create a silent, context-only shot. Use narrator voice-over for establishing shots, actions,
  memories, location changes and other visuals where nobody would naturally speak.
- The narration must add story information, motivations, relationships, political context or a transition the viewer
  needs to understand. Avoid repeating an action that the viewer can already see.
- For a six-second shot, aim for 4–6 seconds of natural Vietnamese narration. Write a sufficiently informative
  line, typically around 20–28 Vietnamese syllables, and adjust it to the measured TTS duration. Fit the voice to
  the shot duration while preserving natural pauses.
- Character dialogue must identify the speaker and set `delivery` to `speech` or `thought`. Narration has no
  character speaker and uses the approved narrator voice.
- Preserve the chapter's sequence, character motivations, continuity, visible effects and important plot details.
  Check every shot for a nonempty `dialogue` before submitting the screenplay.

For an existing episode, improve narration using audio-only revisions so approved stills and generated clips can be
reused. Return the complete screenplay and its scene and shot structure.
