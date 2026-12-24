---
name: create-image
description: How to write prompts, choose between the installed image models, set up LoRAs and pick generation settings for pictures made in chat. Use for any request to draw, generate or refine an image.
---

# Create image

The knowledge behind the image tools (generate_image, queue_images, danbooru_prompt, image_settings,
list_loras, civitai_search, add_lora, image_queue, remove_lora): which model fits the request, how to
write its prompts, how LoRAs work, and which settings matter. The tools' own descriptions cover their
parameters; this skill covers the judgement.

## Choosing the model

Read the account's current model and settings with image_settings before generating. The built-in models:

| Model | Prompts | Suited to | Defaults: size · steps · CFG · sampler |
| --- | --- | --- | --- |
| WAI-Illustrious v17 (SDXL) | Danbooru tags | anime and illustration | 1280×1280 · 18 · 6 · euler a / normal |
| FLUX.2 klein 9B | plain sentences | photos, illustration, text inside the picture | 1024×1024 · 4 · 1 · euler |
| Krea 2 Turbo | plain sentences | photoreal people and scenes | 1024×1024 · 8 · 1 · ER-SDE |

- Stay on the user's current model unless they ask to switch or the subject plainly calls for another
  one (anime → Illustrious; photoreal people → Krea 2; lettering inside the picture → FLUX.2).
  Switching goes through image_settings, and say that you did it.
- Any SDXL or SD 1.5 checkpoint in the model folder is detected automatically and can be chosen the
  same way.
- FLUX.2 and Krea 2 are step-distilled: built for 4 and 8 steps at CFG 1. Higher steps or CFG are
  possible (up to 12 / 16 steps, CFG up to 5) but change the look and cost time.
- Licences: FLUX.2 klein is under the FLUX Non-Commercial License; Krea 2 Turbo under the Krea 2
  Community License. Mention them when the user asks about commercial use.

## Writing prompts

### Tag models (Illustrious, SDXL, SD 1.5)

Comma-separated Danbooru tags — lowercase with underscores, never sentences. Call danbooru_prompt to
turn a plain description into tags: it checks them against Danbooru (aliases resolved, near misses
matched, unknown ones flagged) and keeps LoRA trigger words and user-typed tags when they are passed
as keep_tags.

Order: subject count (1girl, 2boys, solo, no_humans) → named characters with Danbooru's series
qualifier (artoria_pendragon_(fate)), then the series → appearance (hair, eyes, body) → clothing
piece by piece with colours → expression → pose and action → props → setting and background → framing
(portrait, upper_body, cowboy_shot, from_above, looking_at_viewer) → lighting and colours → style or
medium only if asked.

- One idea per tag; only things that can be seen; no abstract words; roughly 15–40 tags.
- Quality tags (masterpiece, best quality, amazing quality) come from the quality_tags setting —
  never write them by hand.
- The negative prompt carries what to avoid; the default is "bad quality, worst quality, worst
  detail, sketch". Add whatever the user explicitly doesn't want.
- Fix the tags danbooru_prompt flags before generating.

### Multiple characters and regional prompting

For distinct characters, pass a `characters` array to `generate_image` or to each `queue_images` task.
Keep the shared scene, interactions, setting and style in the main `prompt`; put each character's identity,
appearance, clothing and individual action in that character's `prompt`. Use Danbooru tags for tag models
and plain sentences for natural-language models. Set `gender` to `girl`, `boy` or `other`; character
count tags are added automatically for tag models when the main prompt has none. Up to four characters
are supported. Character `negative` text joins the global negative prompt; it is not confined to that region.

Use `position` to place a character on a 3×3 grid: `tl`, `tc`, `tr` (top), `ml`, `mc`, `mr` (middle),
or `bl`, `bc`, `br` (bottom). `auto` lays multiple characters out from left to right in array order.
For example, a red-haired girl on the left and a blue-haired boy on the right can use `ml` and `mr`,
with their details in separate character prompts. Avoid repeating conflicting character details in the
shared prompt.

Two enabled characters, or one with an explicit position, trigger regional conditioning when the model's
ComfyUI files are available. Otherwise the prompts are combined: natural-language models receive position
words, while tag models do not get reliable positional placement. The tool result says which path was used;
do not promise exact separation or placement. Regional renders take longer.

### Plain-language models (FLUX.2, Krea 2)

Full sentences; no tags, no quality words, no weight syntax. Both models follow style, specificity and
phrasing closely, so be concrete and consistent.

Order of ideas: subject → action → appearance and clothing → setting → lighting and mood → camera and
framing → style or medium. The most important element goes first.

- Krea 2's own examples append a style term after a comma (for example ", halftone texture"); that
  works here too.
- FLUX.2 renders text: put the exact letters in quotes ("a sign that says HELLO WORLD"). Rendered text
  can still come out distorted — allow a retry.
- At CFG 1 the negative prompt does nothing; phrase avoidances positively where possible
  ("an empty street", not "no cars").

## Refining a result

- Change one thing at a time — prompt, then seed, then settings — so the effect of each change is
  visible.
- The same prompt with a new seed gives variations; reusing an earlier seed reproduces that
  composition.
- Subject missing or wrong: make it stronger and place it earlier. Picture too busy or too literal:
  cut details back.
- When generating, show the user the prompt you settled on (the tags or the sentence) so they can ask
  for edits to it.
- A picture takes roughly a minute at default settings on this machine; Krea 2 Turbo takes a few
  minutes. For several pictures use queue_images and tell the user they arrive as they finish.

## LoRAs

A LoRA adds a character, style or concept. Each one is trained for a single model family —
Illustrious / NoobAI / SDXL / Pony (the SDXL family), SD 1.5, FLUX.2 Klein 9B, or Krea 2 — and
normally applies only to models of its own family.

- list_loras shows the installed LoRAs with their trigger words and suggested weights. Put a LoRA's
  trigger words into the prompt when it is used.
- Weight: the LoRA's suggested weight is the default; 0.6–1.0 is typical. Up to six LoRAs at a time.
- The account's mix_lora_families setting decides whether off-family LoRAs apply at all: off means
  they are ignored; on means they are passed but may still not change the render. If the user
  explicitly wants an off-family LoRA, pass it — the choice is theirs — and warn that it may have no
  effect.
- civitai_search finds LoRAs on Civitai and add_lora installs one — only when the user asks. A
  civitai.com link inside a loras item is downloaded first and its trigger words added automatically.

## Settings

image_settings reads and changes the account's per-model settings — change them only when the user
asks.

- Sizes are multiples of 64 between 512 and 2048; each model offers presets (square, 3:4, 2:3, 9:16
  and the landscape mirrors). FLUX.2 and Krea 2 are tuned around one megapixel.
- The tools accept 1–60 steps and CFG 1–15; the per-model defaults in the table above are the ones
  the app ships with.
- Samplers that run the model twice per step (Heun, DPM 2, DPM++ 2S a, DPM++ SDE) take about twice as
  long; Euler a, DPM++ 2M, DPM++ 2M SDE and UniPC take single.
- Every model keeps its own size, steps and LoRAs; set the model first to change another model's
  settings.
