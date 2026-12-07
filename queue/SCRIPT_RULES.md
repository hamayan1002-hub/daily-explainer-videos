# Script rules for the daily explainer queue

Each file: `queue/NN_<slug>.json` (NN = 01..30, order = publish order). UTF-8, valid JSON.

## Schema
{
  "video_id": "<slug>",                      // snake_case, same as the file name without NN_
  "title": "...",                            // <= 70 chars, curiosity-driven, honest (no clickbait lies)
  "description": "...",                      // 2-3 short paragraphs; last line: "Facts are based on publicly available information from <main source orgs>."
  "tags": ["...", ...],                      // 10-15 lowercase tags
  "sources": ["https://...", ...],           // every source actually used for fact-checking (ignored by the renderer)
  "scenes": [ {"source": "pixabay"|"nasa", "query": "...", "highlight_text": "...", "narration": "..."}, ... ]
}

## Narration
- 15-17 scenes; TOTAL narration 470-500 words (= ~3:00 with the en-US-AndrewNeural TTS voice).
- Each scene 22-40 words, 1-3 short sentences, natural spoken English for a global audience.
- Write numbers/units the way they should be spoken: "kilometers per hour", "degrees Celsius", "about 3.8 centimeters". No abbreviations the TTS would misread, no parentheses, no lists, no emojis.
- Scene 1 = hook (surprising question/fact). Last scene = wrap-up that answers the title. No "like and subscribe".

## highlight_text
- <= 24 characters, punchy, mostly UPPERCASE, usually the key number of the scene ("465°C / 870°F", "90x EARTH PRESSURE", "STILL ACTIVE?").

## source + query (decides the footage)
- "nasa" ONLY for space objects, planets, Earth-from-space, spacecraft, missions. Query 1-3 words ("Saturn rings Cassini", "Earth Blue Marble").
- "pixabay" for everything else: 1-3 concrete VISUAL nouns that stock-video sites have ("deep sea", "storm clouds timelapse", "honeybee flower", "octopus", "lightning storm night"). No abstract words ("pressure", "history", "idea"); avoid queries that mostly return people's faces.
- Vary queries; never reuse the same query twice in one script.
- Check every query returns enough results (helper below) and that the top results' tags actually match the scene.

## Fact-checking (mandatory)
- Verify EVERY number, date, name and claim with web search against reputable sources (NASA, ESA, NOAA, USGS, Smithsonian, Britannica, National Geographic, Guinness, universities / peer-reviewed papers; Wikipedia only as a pointer).
- If sources disagree, use the widely accepted value with "about"/"roughly", or drop the claim. Never invent facts.
- Precise wording: e.g. "one full rotation takes 243 days" (not "one day lasts 243 days" when those differ); "a likely sign" (not "proof") for single studies; say "scientists estimate" for estimates.
- Avoid: medical/health advice, finance, politics, religion, tragedies with victims, living people, conspiracy theories, contested science (unless clearly framed as debated). Bust popular myths only with solid sources.
