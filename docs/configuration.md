# Configuration

Podly reads settings from environment variables and from the Config page at
`/config`. [`.env.local.example`](../.env.local.example) lists every variable.

## How settings are resolved

Environment variables such as `LLM_MODEL`, `WHISPER_TYPE` and `GROQ_API_KEY`
take precedence over values stored in the database or set in the web UI, following
the [12-factor app](https://12factor.net/config) model:

- Podly overlays env vars on the stored values at runtime and never writes them
  to the database.
- The API drops env-controlled fields from config updates, so the UI can't
  override them.
- The web UI shows env-controlled fields as read-only.
- To hand a setting back to the UI, remove the env var and restart.

## Transcription

Podly doesn't run Whisper inside its container. Point it at a transcription
backend:

- **Groq (easiest):** set `WHISPER_TYPE=groq` and `GROQ_API_KEY`. Nothing to
  self-host.
- **Self-hosted (most private):** set `WHISPER_TYPE=remote` and point
  `WHISPER_REMOTE_BASE_URL` at any OpenAI-compatible transcription server, for
  example:
  - [WhisperX API server](https://github.com/Nyralei/whisperx-api-server):
    WhisperX with word timestamps and diarization.
  - [ParakeetX](https://github.com/MaroonBrian1928/parakeetX): a fast server
    built on NVIDIA Parakeet.

```env
WHISPER_TYPE=remote
WHISPER_REMOTE_BASE_URL=http://localhost:8000/v1
WHISPER_REMOTE_MODEL=whisper-1
# WHISPER_REMOTE_API_KEY=   # only if your server requires one
```

To cut ads on exact word boundaries, turn on **Enable Intra-Segment Boundary
Refinement** in the LLM section of the Config page. Podly then asks the server
for word-level timestamps, and falls back to segment-level cuts when the server
doesn't return them.

### Word timestamps

Settings > Advanced > Transcription > "Record word timestamps" (on by default)
asks the transcription service for per-word timing and keeps it with the
episode. The word-level boundary refiner and profanity bleeping need it and
request it regardless of this setting. Episodes that already have saved word
timestamps are not asked again. When the setting is the only reason to record
words, an episode that already has a transcript but no words is left as is rather
than transcribed a second time; words are recorded the next time it is
transcribed from scratch.

Word timestamps are stored gzip-compressed, about 0.13 MB per hour of audio.
Releases before 3.2 stored them as plain JSON (about 0.9 MB per episode), and
left a copy of each file in `data/transcript_artifacts/`. After upgrading:

- A background job compresses the old rows in batches a few minutes after
  startup, then writes `word_timestamps_compressed` in the instance directory so
  later startups skip the scan (delete the file to scan again). SQLite
  keeps the freed pages inside the file, so run `VACUUM` once afterwards to
  shrink it (stop Podly first, or expect writes to wait; it needs about the
  database's size in free disk): `sqlite3 src/instance/sqlite3.db VACUUM`.
- `uv run python scripts/prune_transcript_artifacts.py` lists the leftover
  `transcript_artifacts/` files the database already holds. Add `--apply` to
  move them aside, or `--apply --delete` to remove them.
- Compressed rows can't be read by older releases, so back up the database
  before upgrading if you may roll back.

### Speaker diarization

With `WHISPER_TYPE=remote`, Podly can ask the server to label speakers and
passes those labels to the LLM:

```env
WHISPER_REMOTE_DIARIZE=false
WHISPER_REMOTE_SPEAKER_EMBEDDINGS=false
```

`WHISPER_REMOTE_DIARIZE=true` requests diarization.
`WHISPER_REMOTE_SPEAKER_EMBEDDINGS=true` adds speaker embeddings and needs
diarization on.

### Speaker voiceprints

When both `WHISPER_REMOTE_DIARIZE=true` and `WHISPER_REMOTE_SPEAKER_EMBEDDINGS=true`
are enabled with a backend that returns per-speaker embeddings (such as
[ParakeetX](https://github.com/MaroonBrian1928/parakeetX) PR #23+), Podly stores
each episode's L2-normalised float32 embeddings in `speaker_voiceprint` and
automatically matches them against named `speaker_identity` profiles in the same
embedding space (WeSpeaker ResNet34-LM variants such as pyannote 3.1,
`community-1`, and `speakrs` all map to the canonical `wespeaker-resnet34-lm`
space). Older servers that omit `speaker_embeddings` continue to work without
error.

Matching thresholds can be overridden via environment variables:

```env
VOICEPRINT_AUTO_THRESHOLD=0.80
VOICEPRINT_REVIEW_THRESHOLD=0.60
VOICEPRINT_MIN_MARGIN=0.10
VOICEPRINT_UNKNOWN_GROUP_THRESHOLD=0.80
VOICEPRINT_UNKNOWN_GROUP_CENTROID_FLOOR=0.75
VOICEPRINT_SUGGESTION_MIN_SCORE=0.70
VOICEPRINT_SUGGESTION_MIN_LEAD=0.10
VOICEPRINT_REVIEW_MIN_TALK_SECONDS=60
```

Automatic matching assigns a person to at most one speaker label per episode.
If several labels match the same person, the strongest match is kept and the
others become review suggestions.

Voiceprints can be limited to particular shows. `WHISPER_REMOTE_SPEAKER_EMBEDDINGS`
is the default for every feed, and each feed's **Feed Settings → Speaker
voiceprints** can override it with *On* or *Off*. Leave the global setting off
and turn feeds on for an allow list, or turn it on and switch feeds off for a
block list. Feeds that don't collect voiceprints don't request embeddings
during transcription and are skipped by backfill. Embeddings need
`WHISPER_REMOTE_DIARIZE=true`.

Admins can also manage speakers in the web UI at **`/voices`** (the **Voices**
nav tab):

- **Review Queue:** a **Show** filter and three sections: **Suggestions**,
  **Needs a name** and **Recurring voices** (unknown voices seen in 2 or more
  episodes). A suggestion needs a match score of at least
  `VOICEPRINT_SUGGESTION_MIN_SCORE` (default `0.70`) and a lead of at least
  `VOICEPRINT_SUGGESTION_MIN_LEAD` (default `0.10`): its similarity to the
  suggested person's average voice minus its similarity to the closest other
  person's. Voices with less than `VOICEPRINT_REVIEW_MIN_TALK_SECONDS`
  (default `60`) of talk in total stay out of the default view. Three
  collapsed sections hold everything else: **Low-confidence suggestions**,
  **Guests, one episode** (5 minutes of talk or more) and **Short voices**.
  Nothing is deleted. `unknown` voices are
  grouped by similarity. Each row plays a 6–10s clip from the
  processed audio. Naming a group verifies it and re-runs matching.
  Groups merge on the most similar pairs first, and only when the pair is at
  least `VOICEPRINT_UNKNOWN_GROUP_THRESHOLD` (default `0.80`), the groups
  share no episode, and their average voices are at least
  `VOICEPRINT_UNKNOWN_GROUP_CENTROID_FLOOR` (default `0.75`) similar.
- **Catalogue:** browse every speaker identity by identity or by show, inspect
  appearances (show, episode, date, speaker label, talk time, match score and
  status), and rename or merge identities. *Not this person* removes the name
  from any appearance, including verified ones, and moves it to **Needs a
  name**. Matching skips those until they're named.
- Naming, confirming or merging fails if one person would end up on two speaker
  labels in the same episode. The conflicting episodes are listed; mark *Same
  person* for a diarization split, or skip those episodes.

Use the `voiceprints` Flask CLI group to manage identities and backfill
historical embeddings:

```bash
flask --app app voiceprints import backfills.jsonl
flask --app app voiceprints name <post_id> SPEAKER_00 "Host Name"
flask --app app voiceprints match [--all]
flask --app app voiceprints list [--identity "Host Name"]
```

Each line of the JSONL import file has the shape:

```json
{"post_id": 42, "speaker_label": "SPEAKER_00", "model": "pyannote/speaker-diarization-3.1:speaker-embeddings", "embedding": [0.1, -0.2, "..."], "clean_seconds": 38.5, "identity": "Host Name", "status": "verified", "removed_ad_windows": [[12.5, 48.0]]}
```

`post_guid` may be supplied instead of `post_id`; `clean_seconds`, `identity`,
`status` (`"verified"`, `"auto"`, or `"review"`), and `removed_ad_windows` are
optional. Importing with `"status": "review"` and an `"identity"` creates the
identity and stores the voiceprint as a review suggestion (excluded from
matching centroids) so it appears in the Voices review queue for confirmation.
When `removed_ad_windows` is provided and the post has no stored cut windows
yet, Podly stores it on the post with `cut_stats_source="backfill"`. After
importing backfill rows, Podly automatically runs matching for rows without an
assigned identity.

Episodes processed before speaker embeddings were enabled can also be
backfilled from the remote server: the **Backfill missing voices** button on
the Voices page, or `flask --app app voiceprints backfill [--feed ID] [--post ID]
[--limit N] [--dry-run]`. It waits until no processing jobs are queued, sends
each episode's stored audio (the kept original, or the processed file with
times mapped across the ad cuts) to ParakeetX's `/v1/audio/diarization`
route, and falls back to a diarized transcription on servers without that
route. It never re-downloads episodes and doesn't change transcripts or audio.

### Speaker roles in the ad prompt (experimental)

Two flags, both off by default, tell the ad-detection LLM what role a voice has
had in up to 20 earlier episodes of the same show:

```env
PODLY_SPEAKER_REGULARS_PROMPT_ENABLED=false
PODLY_SPEAKER_AD_VOICES_PROMPT_ENABLED=false
```

- `PODLY_SPEAKER_REGULARS_PROMPT_ENABLED` marks people recognised on most of
  those episodes: `[speaker=SPEAKER_00 regular]`. It needs at least 5 earlier
  episodes with voiceprints.
- `PODLY_SPEAKER_AD_VOICES_PROMPT_ENABLED` marks voices heard almost only in ads
  on at least 2 of them, named or not: `[speaker=SPEAKER_03 ad-voice]`. Voiceprints
  backfilled from audio with the ads already cut hold few ad voices, so this
  may find nothing at first.

Both need voiceprints on for the show. The roles are hints to the LLM and never
keep or cut audio by themselves. Names, scores and counts from earlier episodes
aren't sent. Turning a flag on or off changes the ad prompts of episodes that
have a role, so those are classified again on their next reprocess.

### INA audio segmentation

A transcript holds only words, so the LLM can't hear the music stings and
silences that usually wrap an ad. [inaSpeechSegmenter](https://github.com/ina-foss/inaSpeechSegmenter)
(INA) tags time ranges as `speech`, `music`, `silence` or `noenergy`. With INA
on, Podly:

- adds non-speech regions to the transcript it sends the LLM (for example
  `[122.4] [MUSIC] (5.2s)`), a strong hint that an ad starts or ends there;
- merges ad windows separated only by music or silence, and extends ads at the
  start or end of an episode over the music sting, so cuts leave fewer stray
  jingles and gaps.

INA runs as a separate service and adds an audio-analysis pass per episode, so
it's off by default:

```env
INA_ENABLED=false
INA_BASE_URL=http://localhost:8001
INA_TIMEOUT_SEC=3600
```

Set `INA_ENABLED=true` and point `INA_BASE_URL` at a service that exposes
`POST /segment`, such as [InaFastAPI](https://github.com/MaroonBrian1928/InaFastAPI).
If the service is down, processing still finishes without the INA cues.

## Ad categories

The ad-detection LLM labels each ad it finds as a sponsor read, a promo for
another show (including the hosts' other shows), or the show's own promotion
(Patreon and membership plugs, merch, tour dates, end credits). Sponsor reads are always cut.
The Ad detection section of the Config page sets whether the other two are cut;
by default promos for other shows are cut and a show's own promotion is kept.
Each feed's settings can override both.

A feed's settings also take a short note about the show, up to 500 characters,
that is added to its ad-detection prompt. The prompt also lists sponsors found
in the feed's last 20 processed episodes and the ad-related lines of the
episode's show notes (sponsor sections, promo codes and links).

## Profanity bleeping

Turn on profanity bleeping per feed in the feed's settings. The Output section
of the Config page sets how much padding goes around each bleep.

## Original audio retention

By default Podly deletes the downloaded original audio immediately after
processing finishes (`ORIGINAL_AUDIO_RETENTION_DAYS=0`). Set
`ORIGINAL_AUDIO_RETENTION_DAYS` (or **Settings > Advanced > General > Original
audio retention (days)**) to a positive number of days `N` to keep the original
download for `N` days after processing completes:

```env
ORIGINAL_AUDIO_RETENTION_DAYS=0
```

- While the original is retained, reprocessing an episode reuses the kept file
  instead of re-downloading (preserving byte-for-byte alignment with existing
  transcripts on dynamic-ad-insertion feeds), and the UI shows a **Download
  original** button next to each episode's **Download** button.
- The daily cleanup job removes originals older than `N` days and clears their
  paths without re-queueing the episode. Episode expiry (`Retention (days)`)
  still deletes both files, so whichever retention window is shorter applies.
- Setting `N` back to `0` makes the next daily cleanup remove the originals of
  completed episodes that are still kept.
- Setting `ORIGINAL_AUDIO_RETENTION_DAYS` in the environment makes the field
  read-only in the web UI.

## UI flags

```env
PODLY_HIDE_DISCORD_INTEGRATION=false
PODLY_HIDE_REPORT_ISSUE_BUTTON=false
```

- `PODLY_HIDE_DISCORD_INTEGRATION=true` hides the Discord login button and the
  admin Discord config tab.
- `PODLY_HIDE_REPORT_ISSUE_BUTTON=true` hides the **Report issue** button in the
  nav and mobile menu.

## Stripe billing

The admin cost dashboard can show Stripe subscription revenue next to compute
cost. It's off by default:

```env
PODLY_STRIPE_BILLING_ENABLED=false
STRIPE_SECRET_KEY=
```

While it's off, Podly never loads the Stripe SDK, which saves several MB of RAM.
Set `PODLY_STRIPE_BILLING_ENABLED=true` and `STRIPE_SECRET_KEY` to turn it on.
Podly caches subscription amounts for an hour to limit Stripe API calls.

## Rust writer and sidecar

Both ship in the Docker image and are on by default.

- **Writer (`podly_writer`)** handles every database write over the same RPC
  contract as the Python writer. To roll back, set `PODLY_WRITER_BACKEND=python`.
- **Sidecar (`podly_tools`)** handles the read-heavy and audio-heavy paths. It
  reads SQLite directly and returns the same JSON as the Python routes, which
  keeps large allocations out of the web process. If it fails, Podly falls back
  to Python and logs `falling back to Python` in `src/instance/logs/app.log`.

Each sidecar path has a flag. Set one to `false` to force the Python
implementation, for debugging or parity checks:

```env
PODLY_RUST_AUDIO_ENABLED=true
PODLY_RUST_FEED_XML_ENABLED=true
PODLY_RUST_CHAPTERS_ENABLED=true
PODLY_RUST_FEED_REFRESH_ENABLED=true
PODLY_RUST_JOBS_ENABLED=true
PODLY_RUST_STATS_ENABLED=true
PODLY_RUST_TRANSCRIPT_ENABLED=true
PODLY_RUST_AD_MERGE_ENABLED=true
PODLY_RUST_PROFANITY_ENABLED=true
PODLY_RUST_FEED_POSTS_ENABLED=true
PODLY_RUST_WORD_BOUNDARY_ENABLED=true
PODLY_RUST_CHAPTER_FALLBACK_ENABLED=true
PODLY_RUST_COSTS_ENABLED=true
PODLY_RUST_REPEAT_AD_ENABLED=true
```

`PODLY_RUST_COSTS_ENABLED` serves `/api/admin/costs` and
`/api/admin/costs/calls` from the sidecar. Python still looks up LiteLLM token
prices first, and adds Stripe revenue afterwards when billing is on.
