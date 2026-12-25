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

## Ad classifier presets (whole-episode / one-shot mode)

By default, Podly classifies ads in segment-count chunks using the `offsets`
output format. For large-context models (such as `gemini/gemini-3-flash-preview`),
you can configure the existing LLM classifier for whole-episode classification
via Settings > Advanced > LLM (**Whole-episode (one-shot) preset** / **Chunked
(default)**) or environment variables:

```env
CLASSIFIER_MAX_CHUNK_SECONDS=7200
CLASSIFIER_CHUNK_OVERLAP_SECONDS=900
CLASSIFIER_OUTPUT_FORMAT=spans
```

- `CLASSIFIER_MAX_CHUNK_SECONDS`: optional duration-based chunk ceiling in
  seconds (must be greater than `0`). Leave unset for default segment-count
  chunking. If a chunk exceeds token or TPM limits, Podly shrinks and splits it
  automatically.
- `CLASSIFIER_CHUNK_OVERLAP_SECONDS`: overlap in seconds between adjacent
  duration-based chunks (default `0`; `900` in the whole-episode preset). Must
  be `>= 0` and strictly less than `CLASSIFIER_MAX_CHUNK_SECONDS` when duration
  chunking is enabled.
- `CLASSIFIER_OUTPUT_FORMAT`: `offsets` (default) or `spans`. In `spans` mode,
  the model returns start/end timestamp spans mapped to transcript segments by
  segment midpoint, using the interleaved speaker + INA stream when both are
  available and CSV otherwise. Spans meeting `min_confidence` are stored with
  label `ad` and removed from the audio; below-threshold spans are also stored
  as `Identification` rows with label `ad_candidate` (shown as **possible ad**
  in the episode stats Identifications tab) for inspection and are not cut from
  the audio.

`spans` mode uses its own prompts and doesn't label ad categories. The promo
settings under [Ad categories](#ad-categories), global and per feed, have no
effect in this mode: every span meeting `min_confidence` is cut. The feed's
ad-detection note, recent sponsors and show-note lines aren't added to the
prompt either.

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
