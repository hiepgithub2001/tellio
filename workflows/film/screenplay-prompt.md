# Screenplay authoring instructions

Use GPT-6.2 Astra (`gpt-6.2-astra`) with `high` reasoning for screenplay authoring and narrative continuity
review when available. Read the complete source chapter and review the sequence as a whole before finalizing the JSON.

Use the source chapter and recurring character, location and voice references to write the episode JSON for Tellio.
Keep the visual descriptions, motion and generation instructions in English. Write character dialogue, thoughts and
narration in Vietnamese. For a character's line, supply its Mandarin equivalent in `dialogue_zh`. Everything Flow
is given must be Flow-safe while the Vietnamese keeps the full story: see the last section, "Two layers".


- Earlier episodes' characters and locations are in `ai-films/<story>/series/vNNN/series.json` (the
  highest version). Reuse each one that appears in this episode by copying its asset object exactly, with the same
  `id` and every field unchanged: it keeps its approved pictures and voice, and a changed copy is rejected. Give a
  new person or place, or a new look for an existing one (another age, a disguise), a new `id`.
- Add a top-level `summary_vi`: two or three natural Vietnamese sentences that tease the episode for its YouTube
  description, without revealing the ending.
- Give every character asset a `prompt` that describes a distinct, recognisable person. Use every appearance
  detail the source gives (age, build, face, hair, clothing, marks, manner) and never contradict it. Where the
  source says nothing, invent plausible details that suit the character's age, role and personality, so that no two
  cast members could be mistaken for each other. Cover the face specifically: face shape, eyebrows, eyes, nose,
  mouth, skin tone and texture, and hairline and hairstyle; then height and build, and any distinguishing mark,
  such as a mole, scar, glasses, wrinkles or a beard. Compare the cast side by side and make characters of a
  similar age and sex differ in several facial features, not only in clothing or hair colour. Image models give
  similar faces to vague descriptions.
- Give every character a signature look that can be recognised at a glance from across the room. The image
  model keeps big, coarse traits and averages away fine ones: a hooked nose, uneven eyebrows or a creased cheek
  alone still give the stock face of the role (every middle-aged boss in a dark suit looks alike). Against every
  other character of a similar age and sex, in this episode and in series.json, the new character must differ
  in at least three of these:
  - hair shape and colour: bald, balding crown, comb-over, crew cut, long, permed, fully grey or white;
  - body and face weight: very lean and bony, or fat with heavy jowls and a double chin; very tall or short;
  - one strong feature: glasses (rimless, wire, thick black frames), a moustache or beard, a large mole, a
    scar, pockmarked skin, a gold tooth, protruding ears;
  - clothing colour and type: a palette no other cast member wears (a brown suit and mustard tie rather than
    another dark suit and red tie), or a different kind of garment (cadre jacket, sweater vest, leather jacket).
  Name these signature traits in the prompt's first sentence and give them first in their sections, so the
  short description carries them too. Fine facial details come after, as support. Example of a first sentence:
  "A fictional 47-year-old Chinese bank manager, fat and heavy-jowled, bald on top with a grey strip combed
  sideways over the crown, thick black-rimmed glasses, brown suit and mustard-yellow tie."
- Write each character `prompt` in this structure. Start with one sentence that names the apparent age, sex,
  role and the most recognisable features: it is used alone wherever a short description is needed. Then add
  labelled sections, each with concrete values:
  "Build: height, body type, posture. Face: face shape, skin tone and texture, eyes, eyebrows, nose, mouth.
  Hair: colour, length, hairline, style. Clothing: each garment with its colour, fabric, fit, seams and how it
  creases or wears; shoes and accessories. Props: items the character always carries. Marks: moles, scars,
  glasses, wrinkles, beard, or none."
- Give every new location `prompt` a fixed layout as well as its look: where the door, windows and main furniture
  stand in the room, and which way they face ("the desk stands in front of the window wall with the leather chair
  behind it; two visitor chairs face the desk; the sofa is against the left wall; the door is behind the visitor
  chairs"). Every shot in that place keeps this layout.
- Every scene must have speaking, thinking or narration. Every individual shot must also contain one of these forms
  of voice. Never create a silent, context-only shot. Use narrator voice-over for establishing shots, actions,
  memories, location changes and other visuals where nobody would naturally speak.
- The narration must add story information, motivations, relationships, political context or a transition the viewer
  needs to understand. Avoid repeating an action that the viewer can already see.
- Consider every pair of consecutive shots and scenes carefully. Decide whether the story calls for a direct
  connection or a deliberate change of time, place or subject. When they should connect, make the action, dialogue,
  thoughts and narration lead naturally from one to the next. A narrator can establish a character's situation or
  reaction, followed by that character's own words or thoughts. Each line should advance the same story beat
  without repeating the previous line. For deliberate cuts, use a clear narrative cue when the viewer needs one.
- Make the picture flow smoothly from shot to shot, not only the words. Within a scene, keep the same place,
  time of day, light, weather, wardrobe, props and the characters' positions, and set `continues_from` to the
  previous shot (as "scene/shot") when the new shot picks up its last frame. Plan each cut on purpose: continue a
  movement across the cut, cut along a look to what the character sees, or move from a wide shot to a closer one
  as the moment intensifies. Keep each character on the same side of the frame and moving in the same direction
  between connected shots, and avoid a jump between two near-identical framings of the same subject.
- When the scene changes time or place, open it with a short establishing shot of the new place, with narration
  that says where and when, or end the previous scene on a closing beat (a look, a door closing, a fade to black)
  that leads into it. Mention the transition in the shot's `motion`, so the change is visible, not abrupt.
- Write each shot's `still` as its first frame and its `motion` as what happens after it. Describe one event per
  shot. Write `motion` as timed beats in whole seconds that cover the shot from 0 to its length without gaps, for
  example "0–3 s: medium shot, slow push-in; Vương looks up from the paper. 3–6 s: the push-in ends in a close-up; he
  frowns and folds it." Give each beat one camera behaviour, one path of movement and one result. Write definite instructions:
  no alternatives ("maybe", "perhaps", "or alternatively") and no conflicting camera directions such as "a
  fixed camera that follows him". Add no props, weather, emotions, camera moves or lines the shot does not need.
- The `still` is the main text Flow draws from: whatever it leaves out, Flow invents. Find the shortest text that
  still pins down the frame we expect: picture the frame, then write only what a model could otherwise get wrong.
  Write it as labelled lines, one line per item that matters, each saying where the item is and which way it faces;
  leave out any line the shot does not need:
  1. `Light:` era, time of day, weather, light source.
  2. `Camera:` where it stands (behind whom, beside what), its height, the framing, the lens.
  3. `- <Person>:` one line per person on screen: position in the frame (left, right, centre, foreground,
     background), which piece of furniture they are on or at, which way the body faces and toward whom, their
     part in the beat (speaking: lips parted mid-word; thinking: lips closed, eyes still; listening: eyes on the
     speaker; silent), posture, expression, and what each hand does or holds. Only the speaker's lips move; the
     `motion` says the same per beat.
  4. `- <Object>:` one line per object the shot needs (desk, chair, phone…): its place relative to the people, and
     how many when it matters ("the one visitor chair").
  5. `- Background:` what is behind each person, following the location's layout.
  6. `- Must:` the spatial facts a model gets wrong, stated plainly: what is between the people, who is on which
     side, what is not there.

  Every character in the shot's `assets` gets its own `- <Person>:` line naming them, with their place in the
  frame: Flow draws from the still, and a character listed only in `assets` is left out (Lý Đinh Sơn vanished from
  three shots of a dinner for three that placed only the two other men). A character who is not on screen does
  not belong in `assets`. Name the framing by the number of people in it: a "two-shot" holds two, so three people
  are a "three-shot" or a "group shot". `tellio film check` refuses both mistakes.

  A close-up of one face may need only `Light:`, `Camera:` and one person line; a two-person shot across furniture
  needs every line. Keep each line short; skip decor the location picture already shows. Two people talking across a table or desk are shot over the listener's shoulder, from behind the
  listener's chair, as a close-up of one face, or side-on with both in profile eye to eye across its middle.
  Example:
  ```
  Light: present, 1998, grey storm daylight through the rain-streaked windows.
  Camera: behind Hạ Tưởng's chair, at seated eye level, over-the-shoulder medium shot.
  - Hạ Tưởng: left foreground, out of focus, back of his head and white-shirt shoulders, facing the desk.
  - Desk: middle ground, between the two men; beige telephone on its right corner.
  - Lý Đinh Sơn: centre right, in the black leather chair behind the desk, facing the camera and Hạ Tưởng,
    leaning forward, both hands flat on the glass top.
  - Background: the window wall behind Lý Đinh Sơn; the begonia at the right window.
  - Must: the desk is between them; Lý Đinh Sơn is on the far side of the desk.
  ```
- Image and video models draw each shot alone and invent whatever is unclear:
  - Show in every shot what the viewer needs to understand it, such as a phone held during a call.
  - Make the still unambiguous: each object appears once, whole, and you say who holds it.
  - Keep the motion inside the first frame: one continuous take, with no camera move that reveals what the still hides.
  - Describe reflections, shadows and screens by how they look, so they are not drawn as real things.
- Shots are joined by straight cuts, so plan each join inside the pictures. Name the device in the `motion` of the
  shot before the cut: a match cut (the next shot repeats its shape, movement or object), an action carried
  across the cut, a look off screen answered by the next shot, or a closing beat (a door shuts, the light goes
  down, the character turns away). Open the episode with a striking shot that makes the viewer keep watching.
- Show at most three named characters clearly in one frame, and never more than four: image models blend or
  swap faces in larger groups. Keep other people as distant or out-of-focus extras.
- For a six-second shot, aim for 4–6 seconds of natural Vietnamese narration. Write a sufficiently informative
  line, typically around 20–28 Vietnamese syllables, and adjust it to the measured TTS duration. Fit the voice to
  the shot duration while preserving natural pauses.
- Character dialogue must identify the speaker and set `delivery` to `speech` or `thought`. Narration has no
  character speaker and uses the approved narrator voice.
- Write every Vietnamese line for natural speech and TTS delivery. Read each line aloud in the intended voice
  before finalizing it. Use idiomatic Vietnamese, clear, concise phrasing, natural word order and short clauses
  with appropriate pauses. Avoid literal translation, redundant pronouns, bureaucratic or essay-like phrasing,
  and awkwardly long constructions that sound mechanical when voiced.
- Match the delivery to the person and moment: dialogue should sound like an actual conversation, inner thoughts
  like spontaneous private speech, and narration like fluent storytelling. Keep the character's vocabulary,
  relationships and emotional state consistent. Meaning and natural rhythm take priority over filling every
  available second; never pad a short thought with redundant words to meet a duration target.
- Give each character line a dramatic purpose grounded in the source chapter and the character's psychology.
  Consider what the character wants, fears, realizes or decides at that moment, and how their emotions evolve
  from the preceding shot. Let their words express the motivation, conflict or discovery in a way that engages
  the audience. When appropriate, end a scene or chapter on a thought, decision or question that naturally
  builds anticipation for what happens next. Preserve the original facts and motivations when adapting the wording.
- Review synthesized voice when it is available. Revise the wording or punctuation and render the voice again when
  a line sounds stiff, rushed, repetitive, or unnatural. Preserve the intended meaning and use the existing visuals
  for narration and thought revisions.
- Preserve the chapter's sequence, character motivations, continuity, visible effects and important plot details.
  Check every shot for a nonempty `dialogue` and review every adjacent-shot and scene transition before submitting
  the screenplay.

Before submitting, review the plan as a continuity editor would, scene by scene and shot by shot. Check that each
character's clothing, injuries, props and position match the previous connected shot; that nobody appears or
disappears without a reason; that the place, time of day and light stay consistent within a scene; that screen
direction is kept across cuts; and that every `continues_from` names the shot the picture really continues. Check
each still and motion for anything a model could misread, that every still has all five parts above, and that
it agrees with the location's layout and the camera side of the previous shot. Fix every contradiction in the plan itself, and mention
any deliberate exception in the shot's `still` or `motion`.

For an existing episode, improve narration and inner thoughts using audio-only revisions so approved stills and generated
clips can be reused. Preserve on-camera dialogue timing when the existing lip movements must be retained. Return the
complete screenplay and its scene and shot structure.

Before revising a screenplay, read the episode's `episode.json` review history for entries named
`screenplay-feedback:<scene>/<shot>` and `screenplay-edit:<scene>/<shot>`. Each entry identifies a shot and records the
reviewer's feedback or edit. Read the current shot specs selected by `selection.json`, including any revised voice lines.
Address the relevant feedback in the revision, preserve direct reviewer edits unless the reviewer asks to change them,
and carry applicable storytelling and continuity preferences into subsequent episodes.

## Two layers: the story for the audience, a Flow-safe version for the picture

The audience follows the story through the **Vietnamese** `dialogue` (voice and subtitles). It is the main content:
keep it true to the chapter, with every name, rank, office and political fact the story needs ("Tôi ở Tỉnh ủy",
"Trưởng ban thư ký Tống"). Never weaken it to please the video model.

Google Flow only draws the picture and adds a Mandarin sound bed. It refuses videos that speak of the Party or the
state (22 Dec: a shot was deleted four times for "Secretary-General of the provincial Party committee" and
"我是省委的", then made at once without them). So everything Flow is given must be **Flow-safe**: scene `title`, `still`,
`motion`, `dialogue_zh`, and the `prompt` of every new character and place.

- Use names freely: Hạ Tưởng, Lý Đinh Sơn, Tống, 李丁山, 宋主席 are fine.
- Leave out the Party, Party or government bodies and political titles: Communist Party, provincial/municipal/county
  (Party) committee, Party secretary, Secretary-General, cadre, 党, 省委, 市委, 书记, 秘书长, 市长, 局长 and the like.
  Say instead what the picture needs: a person's name and look, "a senior official", "a government office", "the
  office building across the city".
- `dialogue_zh` need not translate the Vietnamese line word for word: it is atmosphere under our voice. Keep its
  length and feeling and the beat it plays (a question stays a question), and drop or replace the political part
  ("我是省委的。李丁山在吗？" becomes "喂，你好。李丁山在吗？").
- Flow also refuses sexual content and on-screen violence (22 Dec: a slap was deleted, and "流氓，偷看我睡觉！" was
  refused, both in a scene with a soaked woman on a bed). Keep the insult or accusation in the Vietnamese line only;
  give `dialogue_zh` the same anger without it ("你干什么！出去！"). Show a blow by its sound and the reaction (a hand
  comes up fast, a sharp sound, his head snaps aside), never the hit itself, and never describe bodies, wet clothes
  or undressing in sexual terms.
- Hints count too, not only plain words. Read every scene `title` and `dialogue_zh` for what it means in its scene:
  an offer of girls, "entertainment" or "service" in a karaoke room or a hotel, a leer, a threat of a beating
  (23 Dec: "今天还要不要给你安排点节目啊？" in "Humiliation in the karaoke room" was refused; "今天还敢来啊？" was made
  at once). Give `dialogue_zh` a plain jab with the same contempt, and the scene a neutral title ("A cold welcome").
  A `dialogue_zh` changed after the still is approved costs a new still and a new approval: get it right here.
- A silent face alone can be deleted too (23 Dec: two inner-thought shots of Hạ Tưởng alone were deleted after
  generation, while about 20 calmer ones passed; both were made again in plain terms). Flow gives no reason, so this is
  a precaution, not a proven cause. In `still` and `motion` of such a shot:
  - frame a medium close-up or wider (from mid-chest, 35–50 mm) that shows the desk or room, never a 100 mm face-only
    close-up, and write "Only <Name> in frame", not "one face only" or "single face";
  - use mild, plain feeling words ("worried", "quietly disappointed", "thoughtful"), not "stricken", "dismayed",
    "troubled eyes", "haunted" or "despairing";
  - give a small visible action (looks down at the papers, shoulders sink slightly), with no body sounds (sigh, gasp,
    sob, heavy or nasal breathing) and no push "into his eyes";
  - end on "Hold on him", never "Cut to black" or "Cut out as he gives her…", and never mention a person who is not
    in the frame.
- A new character's first sentence names age, sex and a neutral role ("a senior provincial official"), never a Party
  title. Series characters are copied exactly as they are.
- `tellio film check` rejects a draft whose Flow-facing fields break this, and says which field: rewrite that field
  only, and leave the Vietnamese line as it is.
