# [3.4.0](https://github.com/MaroonBrian1928/podly_pure_podcasts_x/compare/v3.3.1...v3.4.0) (2026-12-18)


### Bug Fixes

* **detection:** stop later steps from cutting promos set to keep ([d7da3ce](https://github.com/MaroonBrian1928/podly_pure_podcasts_x/commit/d7da3ce6b24cef56b132a9787368bd41f8daccb5))


### Features

* **detection:** label ad categories per segment and drop the excerpt-level penalty ([b34ff87](https://github.com/MaroonBrian1928/podly_pure_podcasts_x/commit/b34ff879440e654561ac451545d0a0ceb5ced30b))
* **scripts:** replay eval chunks without INA tags and speaker labels ([dd6ee9c](https://github.com/MaroonBrian1928/podly_pure_podcasts_x/commit/dd6ee9c9f9a0f77435602f4c056b200c4fec8dec))

## [3.3.1](https://github.com/MaroonBrian1928/podly_pure_podcasts_x/compare/v3.3.0...v3.3.1) (2026-12-06)


### Bug Fixes

* **wrapped:** keep slide controls above the player, scope arrow keys, keep linked sponsors ([c04e80c](https://github.com/MaroonBrian1928/podly_pure_podcasts_x/commit/c04e80c81ece6d1729cfe53992daea5e915b4973))

# [3.3.0](https://github.com/MaroonBrian1928/podly_pure_podcasts_x/compare/v3.2.0...v3.3.0) (2026-12-06)


### Bug Fixes

* **audio:** name transcription chunks for the source codec ([271b2ae](https://github.com/MaroonBrian1928/podly_pure_podcasts_x/commit/271b2ae96491beb15fdcbee338f8f62e36702b2b))
* **auth:** accept feed tokens for episode GUIDs containing slashes ([#288](https://github.com/MaroonBrian1928/podly_pure_podcasts_x/issues/288)) ([85f5d1b](https://github.com/MaroonBrian1928/podly_pure_podcasts_x/commit/85f5d1b4f4f6076a043f9f5cd724b7dcfbca7f41)), closes [#272](https://github.com/MaroonBrian1928/podly_pure_podcasts_x/issues/272)
* **auth:** accept feed tokens only on GET and HEAD ([f89d328](https://github.com/MaroonBrian1928/podly_pure_podcasts_x/commit/f89d3282dd8da10dae06d0ab08d46938cdc051c7))
* **auth:** scope the session original-audio link and drop an unused resolver ([a00e83e](https://github.com/MaroonBrian1928/podly_pure_podcasts_x/commit/a00e83ea8dd77e015bcba8f8a832d364d62dc3e2))
* **billing:** keep Stripe webhook verification details out of logs ([382adc3](https://github.com/MaroonBrian1928/podly_pure_podcasts_x/commit/382adc383d4d27eead2aac34add6f5756fecc257))
* **billing:** read Stripe SDK objects as dicts ([448318b](https://github.com/MaroonBrian1928/podly_pure_podcasts_x/commit/448318bbb91a1d0ac0bc7949b4f2ca6d374c39a2))
* **classifier:** match ad predictions that point inside a segment ([2e224ee](https://github.com/MaroonBrian1928/podly_pure_podcasts_x/commit/2e224eee8fb75b5ffb9c0528d5a2b29e76f6e54c))
* keep feed tokens and audio tracks consistent across feeds and cut paths ([53cefa7](https://github.com/MaroonBrian1928/podly_pure_podcasts_x/commit/53cefa74d98ffea2900ad3a2f34ec20a190b4a90))
* **llm:** drop sampling params for models that reject them ([#294](https://github.com/MaroonBrian1928/podly_pure_podcasts_x/issues/294)) ([ce18680](https://github.com/MaroonBrian1928/podly_pure_podcasts_x/commit/ce18680fc04f2d87baea030edffe830e5e290198))
* **processor:** close the remaining paths that publish unclassified audio ([388795b](https://github.com/MaroonBrian1928/podly_pure_podcasts_x/commit/388795bc023e1e62045acbbb58d3cbc42819eb0e))
* **processor:** fail empty transcription chunks and keep skipped ad marks ([fc58595](https://github.com/MaroonBrian1928/podly_pure_podcasts_x/commit/fc585954a98cecb614c2294b4d24211a32189b3a))
* **processor:** judge transcript coverage by untranscribed speech ([2f73e54](https://github.com/MaroonBrian1928/podly_pure_podcasts_x/commit/2f73e544eacea9d16780a7c96e299b72898aba30))
* **processor:** never publish an episode whose ad classification is incomplete ([814dc0f](https://github.com/MaroonBrian1928/podly_pure_podcasts_x/commit/814dc0f107f65eb70e5b110b1d070c523b0a27d6))
* **processor:** recover from coverage failures and tighten answer checks ([4f11419](https://github.com/MaroonBrian1928/podly_pure_podcasts_x/commit/4f114194456f51da5d89bd033f725b5639329586))
* scope episode tokens to their feed, split the probed track, resolve routed models ([9335dee](https://github.com/MaroonBrian1928/podly_pure_podcasts_x/commit/9335dee0708bd411dd25d4d686bc45a853595858))
* **wrapped:** address review findings ([4ac692e](https://github.com/MaroonBrian1928/podly_pure_podcasts_x/commit/4ac692eb7574b8b2ff4b78d25668c48a7b037963))
* **wrapped:** merge overlapping chapter cuts, reject bad years, neutral sponsor copy ([1a2419e](https://github.com/MaroonBrian1928/podly_pure_podcasts_x/commit/1a2419e5c12f095eacf6bb05c5de0ab30a603810))
* **wrapped:** per-release local times, unknown spend, clearer schedule card ([8eea6c1](https://github.com/MaroonBrian1928/podly_pure_podcasts_x/commit/8eea6c1bc391a18a3248cfe91499950cca566a99))
* **wrapped:** scope queries by year and count implicit feed-1 membership ([4a1846f](https://github.com/MaroonBrian1928/podly_pure_podcasts_x/commit/4a1846fce378b182a920adfc3ba0733b853f9841))


### Features

* **wrapped:** add a yearly Wrapped summary of downloaded episodes ([2be1bf1](https://github.com/MaroonBrian1928/podly_pure_podcasts_x/commit/2be1bf14abdb106c82256fe08dd6ae0372de5194))
* **wrapped:** add marathon, drop day, clockwork and behind-the-scenes cards ([07be6a0](https://github.com/MaroonBrian1928/podly_pure_podcasts_x/commit/07be6a096e5fa0d204c358ac41b4560278da85f2))
* **wrapped:** add sponsor, repeated-ad and swear-jar cards ([a43c33c](https://github.com/MaroonBrian1928/podly_pure_podcasts_x/commit/a43c33cec8ff66a936a373d159617267e1273cdc))

# [3.2.0](https://github.com/MaroonBrian1928/podly_pure_podcasts_x/compare/v3.1.1...v3.2.0) (2026-10-30)


### Bug Fixes

* address review findings on word timestamp storage, tiers and Groq grouping ([6e2ed53](https://github.com/MaroonBrian1928/podly_pure_podcasts_x/commit/6e2ed53f6966e6cbbaa313baba9af112cde8ae52))
* avoid re-transcribing for optional words, tighten tier and cost handling ([d28b7e4](https://github.com/MaroonBrian1928/podly_pure_podcasts_x/commit/d28b7e42d5a398621c456afe6ce5dcc10b9fdc36))
* **classifier:** pace Flex retries, the standard fallback and TPM retries through the token budget ([4276dad](https://github.com/MaroonBrian1928/podly_pure_podcasts_x/commit/4276dad9e5b71732261b10563c10ebf4d8fe1567))
* **classifier:** pace retries against the model the call actually uses ([611bb40](https://github.com/MaroonBrian1928/podly_pure_podcasts_x/commit/611bb408d2fb85ea3718f512ad05e889dd979066))
* **costs:** make the estimated-cost backfill report real results ([ec2012c](https://github.com/MaroonBrian1928/podly_pure_podcasts_x/commit/ec2012ccf556a48cbe156640c0e7a9b7696147a1))
* **costs:** price from the stored cost and count success_heuristic calls ([f8567d4](https://github.com/MaroonBrian1928/podly_pure_podcasts_x/commit/f8567d49a764c470f762bcad8c28b5501dde9dbe))
* **costs:** price legacy rows in the Python calls list like the Rust sidecar ([bef99e5](https://github.com/MaroonBrian1928/podly_pure_podcasts_x/commit/bef99e53937bb554fad1a33e8cc6ebeb975855e5))
* **costs:** price refiner calls that fall back to the heuristic ([c965f78](https://github.com/MaroonBrian1928/podly_pure_podcasts_x/commit/c965f782176c52d8eadace7035b1e30b2811aae6))
* **costs:** reprice stored zeros on the dashboard and apply backfill limits to changed rows ([bd35701](https://github.com/MaroonBrian1928/podly_pure_podcasts_x/commit/bd3570123d95925a921c424f0e26695771f99b9a))
* **costs:** show an error toast when a backfill has failed updates ([e34cd76](https://github.com/MaroonBrian1928/podly_pure_podcasts_x/commit/e34cd7676fda375e36d35c7b0dc126997d54a47f))
* **frontend:** scroll the feed page over the episode list and ignore ResizeObserver loop notices ([a7b0583](https://github.com/MaroonBrian1928/podly_pure_podcasts_x/commit/a7b05834c299a1221c419c16f1da5fa4d9e26fd6))
* **jobs:** compress word timestamps in batches so the scheduler worker stays free ([b26e3e9](https://github.com/MaroonBrian1928/podly_pure_podcasts_x/commit/b26e3e960bfe4a0aa8f613fa6350f02298830503))
* **jobs:** show a Flex-to-standard fallback as a mixed service tier ([8287281](https://github.com/MaroonBrian1928/podly_pure_podcasts_x/commit/82872816828ed1d28b07af13a2d2efdf9c2733f2))
* **jobs:** skip the word timestamp compression scan once nothing is left to compress ([d252c38](https://github.com/MaroonBrian1928/podly_pure_podcasts_x/commit/d252c38b55786f982c55d4ffa36e0c346897efcb))
* pace boundary-refiner LLM calls through the shared token bucket ([b800cc8](https://github.com/MaroonBrian1928/podly_pure_podcasts_x/commit/b800cc8d98dcad92575cd87610c4ab8769e3386f))
* pace every provider attempt and the word-level refiner ([d4e8dd5](https://github.com/MaroonBrian1928/podly_pure_podcasts_x/commit/d4e8dd572ced7c71596c2bc7dee10ea322c55e92))
* read Groq word timestamps from the top-level words list ([c356ae7](https://github.com/MaroonBrian1928/podly_pure_podcasts_x/commit/c356ae79001c61392625a9bfd6ffadbf23535081))
* **refiner:** record usage when a reply is valid JSON without the required fields ([9634de0](https://github.com/MaroonBrian1928/podly_pure_podcasts_x/commit/9634de0485624d86d4f834ac6e5d22cb83623382))
* **scripts:** compare segment numbers and survive an unreadable column in the artifact prune script ([cd3204c](https://github.com/MaroonBrian1928/podly_pure_podcasts_x/commit/cd3204cd91e5cc1be3f7429fe5994208ded018b0))
* **scripts:** read gzip-compressed word timestamps in the artifact prune script ([192c19d](https://github.com/MaroonBrian1928/podly_pure_podcasts_x/commit/192c19d15f534a8ee8754c5a7aed592cdebe42ca))
* **transcription:** remove the word-timestamp hand-off file once the writer has it ([36b8a7d](https://github.com/MaroonBrian1928/podly_pure_podcasts_x/commit/36b8a7d4d2e8e578265d75cba52eb644ac6daebd))


### Features

* request and persist word-level timestamps from Groq Whisper ([3cd29f8](https://github.com/MaroonBrian1928/podly_pure_podcasts_x/commit/3cd29f85e32d74f2360aabceafe45aa1aa70357a))
* **settings:** migration and Rust writer schema pin for record_word_timestamps ([533e4c8](https://github.com/MaroonBrian1928/podly_pure_podcasts_x/commit/533e4c8fe3371e81df55878b948fa82e1ea48722))
* **settings:** record word timestamps setting on the Transcription page ([f8cfb19](https://github.com/MaroonBrian1928/podly_pure_podcasts_x/commit/f8cfb192bec7c5533ae4bae772189f1e31a991ca))
* **storage:** compress existing word timestamps in the background ([e159857](https://github.com/MaroonBrian1928/podly_pure_podcasts_x/commit/e159857e38621b7dc62797b69e311c9838445c33))
* **storage:** store word timestamps gzip-compressed ([1b76741](https://github.com/MaroonBrian1928/podly_pure_podcasts_x/commit/1b76741043fa28cb0afa2673faf3475a503dca12))

## [3.1.1](https://github.com/MaroonBrian1928/podly_pure_podcasts_x/compare/v3.1.0...v3.1.1) (2026-10-28)


### Bug Fixes

* **frontend:** keep feed settings Save reachable on short screens ([a09154f](https://github.com/MaroonBrian1928/podly_pure_podcasts_x/commit/a09154f2b82b8b9772459fc12be89365a6ec245a))

# [3.1.0](https://github.com/MaroonBrian1928/podly_pure_podcasts_x/compare/v3.0.0...v3.1.0) (2026-10-25)


### Features

* UI refresh and processing stats from exact ad cuts ([#67](https://github.com/MaroonBrian1928/podly_pure_podcasts_x/issues/67)) ([2a58ad9](https://github.com/MaroonBrian1928/podly_pure_podcasts_x/commit/2a58ad97acbcba743f59a47b0984b56c70b4e446))

# [3.0.0](https://github.com/MaroonBrian1928/podly_pure_podcasts_x/compare/v2.1.2...v3.0.0) (2026-10-20)


* feat!: Rust writer and sidecars by default ([bd6d851](https://github.com/MaroonBrian1928/podly_pure_podcasts_x/commit/bd6d8511ebd556c827621cdfbbd5bc7a4c20536f))


### BREAKING CHANGES

* PODLY_WRITER_BACKEND now defaults to rust. Installs
outside the Docker image must set PODLY_WRITER_BACKEND=python or provide
the podly_writer binary.

## [2.1.2](https://github.com/MaroonBrian1928/podly_pure_podcasts_x/compare/v2.1.1...v2.1.2) (2026-09-23)


### Bug Fixes

* **deps:** update dependency @tanstack/react-query to v5.101.2 ([#42](https://github.com/MaroonBrian1928/podly_pure_podcasts_x/issues/42)) ([fe6da6b](https://github.com/MaroonBrian1928/podly_pure_podcasts_x/commit/fe6da6ba8f2b54d41594d318b2bde42d1bceb3c0))
* **deps:** update dependency axios to v1.18.1 ([#43](https://github.com/MaroonBrian1928/podly_pure_podcasts_x/issues/43)) ([bb06286](https://github.com/MaroonBrian1928/podly_pure_podcasts_x/commit/bb0628651043aec7caaf294936ae923107d94cc2))
* **deps:** update dependency react-router-dom to v7.18.1 ([#33](https://github.com/MaroonBrian1928/podly_pure_podcasts_x/issues/33)) ([a308725](https://github.com/MaroonBrian1928/podly_pure_podcasts_x/commit/a308725ff2f26180ce0c186f80a7fe1ab9eba0ba))
* **deps:** update dependency tailwind-merge to v3.6.0 ([#44](https://github.com/MaroonBrian1928/podly_pure_podcasts_x/issues/44)) ([627fd10](https://github.com/MaroonBrian1928/podly_pure_podcasts_x/commit/627fd10e0140f5c1c1e3e58c28f2753f3ab67a0b))
* **deps:** update ghcr.io/astral-sh/uv docker tag to v0.11.26 ([#30](https://github.com/MaroonBrian1928/podly_pure_podcasts_x/issues/30)) ([c87f17f](https://github.com/MaroonBrian1928/podly_pure_podcasts_x/commit/c87f17fceb00014880e0318b0848d0fae25be470))
* **deps:** update react monorepo to v19.2.7 ([#31](https://github.com/MaroonBrian1928/podly_pure_podcasts_x/issues/31)) ([74f52d5](https://github.com/MaroonBrian1928/podly_pure_podcasts_x/commit/74f52d5f627176044f57982fc92b3afbc13e4372))
* **deps:** update rust crate anyhow to v1.0.103 ([#36](https://github.com/MaroonBrian1928/podly_pure_podcasts_x/issues/36)) ([314bd13](https://github.com/MaroonBrian1928/podly_pure_podcasts_x/commit/314bd1321513cb3fd17f5b032be40530fb3c486e))
* **deps:** update rust crate chrono to v0.4.45 ([#37](https://github.com/MaroonBrian1928/podly_pure_podcasts_x/issues/37)) ([1783f70](https://github.com/MaroonBrian1928/podly_pure_podcasts_x/commit/1783f70fade4853742376216766ec7f47131b39e))
* **deps:** update rust crate id3 to v1.17.0 ([#45](https://github.com/MaroonBrian1928/podly_pure_podcasts_x/issues/45)) ([2d23236](https://github.com/MaroonBrian1928/podly_pure_podcasts_x/commit/2d23236fee05f42eaf0c6eb43c255e04b22c0d45))
* **deps:** update rust crate regex to v1.12.4 ([#38](https://github.com/MaroonBrian1928/podly_pure_podcasts_x/issues/38)) ([47d57f0](https://github.com/MaroonBrian1928/podly_pure_podcasts_x/commit/47d57f0a10c3b2736549961b6af06e58d20200b0))
* **deps:** update rust crate rusqlite to 0.40 ([#34](https://github.com/MaroonBrian1928/podly_pure_podcasts_x/issues/34)) ([ba636c7](https://github.com/MaroonBrian1928/podly_pure_podcasts_x/commit/ba636c7e40e696c7715effab1942bb1175dc6f87))
* **deps:** update rust crate serde_json to v1.0.150 ([#39](https://github.com/MaroonBrian1928/podly_pure_podcasts_x/issues/39)) ([03b62ee](https://github.com/MaroonBrian1928/podly_pure_podcasts_x/commit/03b62eee2ed412dc06922a5ebbab7cc0db2ea47c))
* **deps:** update rust crate uuid to v1.23.4 ([#40](https://github.com/MaroonBrian1928/podly_pure_podcasts_x/issues/40)) ([d4f24f7](https://github.com/MaroonBrian1928/podly_pure_podcasts_x/commit/d4f24f7447eeae7e39e9ceb235520c4539ff71df))

## [2.1.1](https://github.com/MaroonBrian1928/podly_pure_podcasts_x/compare/v2.1.0...v2.1.1) (2026-06-30)


### Bug Fixes

* **frontend:** resolve eslint errors blocking a lint gate ([37b13da](https://github.com/MaroonBrian1928/podly_pure_podcasts_x/commit/37b13dac2ee31630de05dc476d3cbd62ce16bc73))

# [2.1.0](https://github.com/MaroonBrian1928/podly_pure_podcasts_x/compare/v2.0.3...v2.1.0) (2026-06-09)


### Features

* Add an admin-only troubleshoot endpoint for failed posts that gathers the raw ([429733d](https://github.com/MaroonBrian1928/podly_pure_podcasts_x/commit/429733d0034539a4bd14ca3c98a148dabddf4d76))
* Implement word-level chapter refinement using LLM ([1db7a68](https://github.com/MaroonBrian1928/podly_pure_podcasts_x/commit/1db7a6869ce9e827b4ba93d19e2798efe0a92108))

## [2.0.3](https://github.com/MaroonBrian1928/podly_pure_podcasts_x/compare/v2.0.2...v2.0.3) (2026-05-31)


### Bug Fixes

* correct type hint for user_feeds relationship in Feed model ([035de53](https://github.com/MaroonBrian1928/podly_pure_podcasts_x/commit/035de5392e0681b817b8f0c2d24cdb8656669391))

## [2.0.2](https://github.com/MaroonBrian1928/podly_pure_podcasts_x/compare/v2.0.1...v2.0.2) (2026-05-30)


### Bug Fixes

* **ci:** build arm64 natively and publish release images via workflow_run ([469faaf](https://github.com/MaroonBrian1928/podly_pure_podcasts_x/commit/469faafc822b6dc52f8ccd02c694ff9bdf2438c1))

## [2.0.1](https://github.com/MaroonBrian1928/podly_pure_podcasts_x/compare/v2.0.0...v2.0.1) (2026-05-30)


### Bug Fixes

* add missing call cost calculation call to chapter creation and boundary refiner ([13eef36](https://github.com/MaroonBrian1928/podly_pure_podcasts_x/commit/13eef3688d2f647105aa5256c01e832be92c1c9f))

# [1.3.0](https://github.com/MaroonBrian1928/podly_pure_podcasts_x/compare/v1.2.1...v1.3.0) (2026-05-29)


### Bug Fixes

* fix jemalloc integration and logging for scheduled memory trims ([9071366](https://github.com/MaroonBrian1928/podly_pure_podcasts_x/commit/90713667dafaf59fb54d5fdecb0c6c34c6c32cd0))
* tighten up css for mobile and refactor sort button ([0450392](https://github.com/MaroonBrian1928/podly_pure_podcasts_x/commit/045039221e8162b371748ba95256ef38681c349f))
* Use scalar_subquery() (a SELECT construct) so SQLAlchemy doesn't coerce a Subquery into a select() at IN()-time and emit a SAWarning. ([82e4a37](https://github.com/MaroonBrian1928/podly_pure_podcasts_x/commit/82e4a37fc1d7f8b62c1722cbaf7d21135ada041a))


### Features

* Add cached prompt tokens tracking to ModelCall and update related processing logic across components ([c7b399a](https://github.com/MaroonBrian1928/podly_pure_podcasts_x/commit/c7b399abb6abcc7b52756f90b3b045195cdf22e2))
* add litellm noise suppression and improve error logging in AdClassifier ([c1257d4](https://github.com/MaroonBrian1928/podly_pure_podcasts_x/commit/c1257d427cc7354bb51efedc6e009957d148921b))
* add LLM service tier configuration and handling ([8f0e52d](https://github.com/MaroonBrian1928/podly_pure_podcasts_x/commit/8f0e52d647ca5549953f5543233c7c563f28d6dd))
* add Rust sidecar support for fetching feed posts and added memory trimming jobs to manage memory usage effectively during idle periods. ([0c21b08](https://github.com/MaroonBrian1928/podly_pure_podcasts_x/commit/0c21b08e1b4ee791bc70753b06fabcde11657b6a))
* Add service tier tracking to ModelCall and related processing ([9b67147](https://github.com/MaroonBrian1928/podly_pure_podcasts_x/commit/9b67147d10f0b3c90aa6062a634f6c7a76a6328d))
* Add token usage tracking to ModelCall and update related processing logic and display in modelcall ui ([50059af](https://github.com/MaroonBrian1928/podly_pure_podcasts_x/commit/50059affc7176da92ca56117086f415f68503dd4))
* Add total audio hours calculation and display in cost summary ([21f431e](https://github.com/MaroonBrian1928/podly_pure_podcasts_x/commit/21f431e861c1973bb8b60a1a271b1d7518ffcbc5))
* Enhance chapter text truncation to include mid-block content for better chapter title generation ([88c95b5](https://github.com/MaroonBrian1928/podly_pure_podcasts_x/commit/88c95b5161109a90e05202fd517f0191887cd8cb))
* Enhance service tier tracking with in-flight status and duration calculations. Unify UI between job page and episode list ([0fb68f5](https://github.com/MaroonBrian1928/podly_pure_podcasts_x/commit/0fb68f57d5954c79b8f6cb15c46d922530ea759c))
* Implement delete_model_calls_for_post_by_model_name action and update related processing logic to ensure idempotency during re-runs ([c9fbf81](https://github.com/MaroonBrian1928/podly_pure_podcasts_x/commit/c9fbf81d01097ed448a0ee1a46435d86d7c05fb9))
* implement dotenv loading functionality and add tests for environment variable management ([257d948](https://github.com/MaroonBrian1928/podly_pure_podcasts_x/commit/257d948da0a62acea14e9f8c1d1ba5ad9218773d))
* Implement token backfill functionality for legacy ModelCall entries and add related API endpoint ([2aafced](https://github.com/MaroonBrian1928/podly_pure_podcasts_x/commit/2aafceddb21657cc8e040e92819ec1164c3d10ac))
* Modify logging setup to prevent file handler attachment during pytest runs, ensuring test logs remain separate from production logs. ([f206af2](https://github.com/MaroonBrian1928/podly_pure_podcasts_x/commit/f206af2fe71abf5a83b7408f1f0657b55607bcde))
* Refactor chapter processing functions to improve chapter start time adjustments and ensure output spans full audio duration ([7616c89](https://github.com/MaroonBrian1928/podly_pure_podcasts_x/commit/7616c89865884c8f19d71d23b0ed1af59b503440))
* Refactor EpisodeProcessingStatus to use setInterval for smoother time updates and enhance JobProgressCaption with optional tier chip visibility ([9caa0d6](https://github.com/MaroonBrian1928/podly_pure_podcasts_x/commit/9caa0d6f814b87164bf02d71c7d7707faf5f6ecf))
* ship memory_followups plan (log rotation + word-boundary & ([e5e09af](https://github.com/MaroonBrian1928/podly_pure_podcasts_x/commit/e5e09af05e8d1fe0bb254421bc0727d03ffbd221))
* Update chapter processing parameters to allow longer context in chapter titles and enhance feed generation logic to hide posts with active processing jobs ([3ba388f](https://github.com/MaroonBrian1928/podly_pure_podcasts_x/commit/3ba388f49c86abba1ee3e4cefbc9540cf49bf204))

## [1.2.1](https://github.com/MaroonBrian1928/podly_pure_podcasts_x/compare/v1.2.0...v1.2.1) (2026-05-15)


### Bug Fixes

* Add SQLite journal size limit and corresponding test ([f237895](https://github.com/MaroonBrian1928/podly_pure_podcasts_x/commit/f23789570bd655b1f30bb3c15d6813a894f1cadb))
* Add SQLite journal size limit and fix CI issues ([60ceeb1](https://github.com/MaroonBrian1928/podly_pure_podcasts_x/commit/60ceeb17a8fe35415233706698ce4d5ee020b146))

# [1.2.0](https://github.com/MaroonBrian1928/podly_pure_podcasts_x/compare/v1.1.0...v1.2.0) (2026-05-15)


### Bug Fixes

* add 100vh fallback for older browsers ([93b884a](https://github.com/MaroonBrian1928/podly_pure_podcasts_x/commit/93b884a36c736df6126fb5c5df53eb40c8d1ae70))
* address PR review findings — logging, tests, DRY, docs ([9931407](https://github.com/MaroonBrian1928/podly_pure_podcasts_x/commit/993140794ec1fa54138e88ff670182340373dea4))
* clear SQLAlchemy identity map after each writer command ([2e5a957](https://github.com/MaroonBrian1928/podly_pure_podcasts_x/commit/2e5a957c2a27b75ef873e6ad6def070cf154bb85)), closes [#199](https://github.com/MaroonBrian1928/podly_pure_podcasts_x/issues/199)
* cover all env var fields in read-only UI, API stripping, and runtime overlay ([00ae8a6](https://github.com/MaroonBrian1928/podly_pure_podcasts_x/commit/00ae8a63c144e0397381eb0787fc6f81a9d7dfce)), closes [#196](https://github.com/MaroonBrian1928/podly_pure_podcasts_x/issues/196)
* dark mode contrast and readability tweaks ([fa8fa68](https://github.com/MaroonBrian1928/podly_pure_podcasts_x/commit/fa8fa68a0661485a5be4a21ac1db8cef578056c3))
* don't strip out rich html from podcast feeds. ([bdf5f87](https://github.com/MaroonBrian1928/podly_pure_podcasts_x/commit/bdf5f878215b6af58e610624640c391a3dec6784))
* **feeds:** trust upstream <guid> verbatim and self-heal legacy rows ([812c0f6](https://github.com/MaroonBrian1928/podly_pure_podcasts_x/commit/812c0f698b8e0a5ec7d573b95a148fbf005e8f08))
* fix issues with dark mode text input coloring and sub-settings selector ([2358644](https://github.com/MaroonBrian1928/podly_pure_podcasts_x/commit/2358644b04ccaa0f20f6645ef932b4b788581222))
* fix podcast feed spacing on mobile so buttons shapes behave correctly on mobile layouts ([6ba9bf3](https://github.com/MaroonBrian1928/podly_pure_podcasts_x/commit/6ba9bf3c279ff54111b4a0ee9056abb2cb1c394b))
* fix refresh button being hard coded as black, and transparent borders not being transparent in dark mode ([fdb8b94](https://github.com/MaroonBrian1928/podly_pure_podcasts_x/commit/fdb8b9431225a8f95edc2ba3822c1c7f2711d15b))
* Make the first click both reveal the in-page player and actually start playback, instead of needing a second click. ([85e3c25](https://github.com/MaroonBrian1928/podly_pure_podcasts_x/commit/85e3c2502af59ff3d758b6a0b19f8e60f5e8a4b1))
* mark job as failed when all LLM model calls fail during classification ([a5d2da2](https://github.com/MaroonBrian1928/podly_pure_podcasts_x/commit/a5d2da2d43d3007174b9de9057cb2633348c317c))
* merge duplicate ad_segments JSON keys from local LLMs ([5d19488](https://github.com/MaroonBrian1928/podly_pure_podcasts_x/commit/5d194881aee7760e4268f5fc62951676c173e0ab)), closes [#185](https://github.com/MaroonBrian1928/podly_pure_podcasts_x/issues/185)
* only re-queue failed jobs on cleanup and set step_name on cancel ([2f296c1](https://github.com/MaroonBrian1928/podly_pure_podcasts_x/commit/2f296c1f539c52e07f013c9fc8d79c6a1389c82d))
* preserve rich feed HTML while normalizing problematic whitespace, and generate share/feed URLs with the correct HTTPS scheme behind forwarded proxy headers. ([4585ed0](https://github.com/MaroonBrian1928/podly_pure_podcasts_x/commit/4585ed0bde15968aa48160a2ca218a6a132f7a04))
* re-add response_format to ad classification LLM calls ([aa59013](https://github.com/MaroonBrian1928/podly_pure_podcasts_x/commit/aa59013af4bbfebc156009607aca67366e7af632)), closes [#184](https://github.com/MaroonBrian1928/podly_pure_podcasts_x/issues/184)
* resolve NameError and linting issues ([0113a2d](https://github.com/MaroonBrian1928/podly_pure_podcasts_x/commit/0113a2da8affc0014a76fbada419b4bcb2a9ea99))
* revert cleanup re-queue change, keep cancel step_name fixes ([ddf299f](https://github.com/MaroonBrian1928/podly_pure_podcasts_x/commit/ddf299f2ac176b68aba9168beb46e807ecd99ada))
* scope post guid and download_url uniqueness per feed ([8ab6734](https://github.com/MaroonBrian1928/podly_pure_podcasts_x/commit/8ab67340cfa1546702dd876633accbe9a4a74f06)), closes [#186](https://github.com/MaroonBrian1928/podly_pure_podcasts_x/issues/186) [#192](https://github.com/MaroonBrian1928/podly_pure_podcasts_x/issues/192)
* **tests:** stabilize flaky post cleanup tests with explicit file mtimes ([56b0eaf](https://github.com/MaroonBrian1928/podly_pure_podcasts_x/commit/56b0eaf0c83937ba91c718c662b954bb03a9b55e))
* update uv version ([45d68ae](https://github.com/MaroonBrian1928/podly_pure_podcasts_x/commit/45d68ae3e28c9ce11883d7688babc1b5cdc6696b))
* use dvh units to prevent bottom cutoff on Android Chrome ([118c2d6](https://github.com/MaroonBrian1928/podly_pure_podcasts_x/commit/118c2d653f610b35bcb819988a041c863d4f40ca))
* use expunge_all() not expire_all() — actually frees identity map ([e2b89d1](https://github.com/MaroonBrian1928/podly_pure_podcasts_x/commit/e2b89d1ad84a93e1bb6642f43ea68e0030649517))
* use original episode duration for ad percentage and timeline stats ([984f9c7](https://github.com/MaroonBrian1928/podly_pure_podcasts_x/commit/984f9c7ff751c93ca061288ccca0af21cc5c293e))
* use original episode duration for processing cost calculation ([bf9a532](https://github.com/MaroonBrian1928/podly_pure_podcasts_x/commit/bf9a5329724fc8663cc7d2a6c313c70877d0c7ca))


### Features

* add ad merge and profanity detection features in rust sidecar ([3f2d80d](https://github.com/MaroonBrian1928/podly_pure_podcasts_x/commit/3f2d80d5c578965e503eafcd6948fd6b1fadf12d))
* Add audio segment processing for INA analysis ([48a348d](https://github.com/MaroonBrian1928/podly_pure_podcasts_x/commit/48a348da9896640f90bf2ef523a9a4721cfbcc78))
* add bleep padding configuration for output settings and update processing logic ([e2c7615](https://github.com/MaroonBrian1928/podly_pure_podcasts_x/commit/e2c76156df999fe0ad1148b8cda3eeee649fb1c5))
* add build options for AMD64 and ARM64 images in Docker workflow ([af5eb48](https://github.com/MaroonBrian1928/podly_pure_podcasts_x/commit/af5eb484ded7ac5c95f9f677bf2281fe113841ae))
* add debug information for post stats including audio paths and processing details ([6fcc0bc](https://github.com/MaroonBrian1928/podly_pure_podcasts_x/commit/6fcc0bc2089d8dc5221c9cf122045f515ca5a930))
* add display time properties for edited and original audio ranges, update processing logic ([510956b](https://github.com/MaroonBrian1928/podly_pure_podcasts_x/commit/510956b62c44ffecd6a16963e78c17d43cf0ae51))
* add function to refine transcript chapter boundaries and enhance processing logic to ensure blocks are too large in long episodes ([2df470c](https://github.com/MaroonBrian1928/podly_pure_podcasts_x/commit/2df470c085108c21518a73e2bb0818295ba8217c))
* add functionality to cancel all queued jobs with API integration and UI support ([0387ec9](https://github.com/MaroonBrian1928/podly_pure_podcasts_x/commit/0387ec92b82822d1a0e04a1882b9f14fceb03dfc))
* add has_bleep_windows flag and update related components for bleep processing to only show component when there is data ([1147440](https://github.com/MaroonBrian1928/podly_pure_podcasts_x/commit/11474402c751c10b2b38209c3d079045e26fd7c8))
* add LLM chapter fallback tagging configuration and related tests ([aa45d06](https://github.com/MaroonBrian1928/podly_pure_podcasts_x/commit/aa45d06050aa43069fd37d35f4cd82f44c067a74))
* add manual workflow inputs for Docker image builds and update conditions for job execution ([6d448d1](https://github.com/MaroonBrian1928/podly_pure_podcasts_x/commit/6d448d112d6a866a452d78dc26eac93277221768))
* Add Sorting Behavior to the podcast feed ([a0b6119](https://github.com/MaroonBrian1928/podly_pure_podcasts_x/commit/a0b6119a11f59550ba98e568c7d845ac5ec06506))
* Add speaker label support and integration settings ([885daba](https://github.com/MaroonBrian1928/podly_pure_podcasts_x/commit/885dabaebcc623270aca3934f4e3c9770e910c0f))
* add stage history tracking to processing jobs ([d52985d](https://github.com/MaroonBrian1928/podly_pure_podcasts_x/commit/d52985df4e5fb35aaeef1fee9c358f5aa95802ef))
* add transcript word timestamps caching and processing improvements ([3de8543](https://github.com/MaroonBrian1928/podly_pure_podcasts_x/commit/3de8543d8497f1977bc36c4943d2bb3d95445124))
* Enhance ad segment processing with edge audio expansion and refined boundary handling ([f946107](https://github.com/MaroonBrian1928/podly_pure_podcasts_x/commit/f9461078314be9a7d7184f844f86db5d8b2ff418))
* enhance audio processing and duration handling across routes and models ([e2f754b](https://github.com/MaroonBrian1928/podly_pure_podcasts_x/commit/e2f754b83819153c693dd5e3eba60532ce527721))
* enhance audio processing with bitrate options and lossless trimming, update tests for new encoding args ([d88b213](https://github.com/MaroonBrian1928/podly_pure_podcasts_x/commit/d88b213d7bd66efe04ad3409f9aa0768eec21df9))
* enhance feed settings handling with chapter fallback logic and validation ([f481d00](https://github.com/MaroonBrian1928/podly_pure_podcasts_x/commit/f481d009fb7dc4b4aa38fb97dc8d1e46a064b6cf))
* enhance processing stats with edited duration and timeline markers for ads and bleeps ([bddae5e](https://github.com/MaroonBrian1928/podly_pure_podcasts_x/commit/bddae5e826cf499713cda7f825d316176e099bd3))
* Extend chapter timestamps to cover entire audio duration for compatibility with podcast players ([931ae75](https://github.com/MaroonBrian1928/podly_pure_podcasts_x/commit/931ae755c98ffb1a695993760b40e96fb5261c49))
* **frontend:** add persisted dark mode toggle and contrast fixes ([0cda964](https://github.com/MaroonBrian1928/podly_pure_podcasts_x/commit/0cda964943e36eb704e4daef55eb03eaa5bb0b88))
* Implement admin cost dashboard and feed subscriber view with new job management actions. ([e3afea6](https://github.com/MaroonBrian1928/podly_pure_podcasts_x/commit/e3afea6e7023948b33c71eacc2b2695fb0e2005c))
* implement audio path resolution in JobManager and add unit tests for validation logic ([6318fd1](https://github.com/MaroonBrian1928/podly_pure_podcasts_x/commit/6318fd1026a4f7c0f0c5eef91f10aa2c8de39bd4))
* Implement audio segment bridging and extraction for improved ad detection ([6ab6110](https://github.com/MaroonBrian1928/podly_pure_podcasts_x/commit/6ab611085647cb4455acfa7755d4c8a16d18fd52))
* implement chunk progress callback for transcription process and update related tests ([9c7a706](https://github.com/MaroonBrian1928/podly_pure_podcasts_x/commit/9c7a706e58235689c1864fa74763c1cf0c32788a))
* Implement feed refresh planning with Rust integration ([3890bf5](https://github.com/MaroonBrian1928/podly_pure_podcasts_x/commit/3890bf5adcd8bce7465a48ac5bd09d09a955a825))
* implement find_existing_processed_audio_path utility and refactor audio path handling in jobs manager and cleanup actions ([c96f183](https://github.com/MaroonBrian1928/podly_pure_podcasts_x/commit/c96f183c007d7d2730dea5f21609d47fc33f7c54))
* implement memory management enhancements with context-aware memory trimming ([3fca154](https://github.com/MaroonBrian1928/podly_pure_podcasts_x/commit/3fca154c441d1eee403752cd4a5d07be4df9eef7))
* implement per-job processing worker and memory management improvements ([72a6ffa](https://github.com/MaroonBrian1928/podly_pure_podcasts_x/commit/72a6ffa51bea174216023abe88f0100eb8e4ad6d))
* Implement profanity filtering and bleeping functionality ([b4b25e8](https://github.com/MaroonBrian1928/podly_pure_podcasts_x/commit/b4b25e818c18f24c8ae0ca3fa56341d1d4d053d5))
* Implement zero-ads guard with auto-retry mechanism ([9b7d543](https://github.com/MaroonBrian1928/podly_pure_podcasts_x/commit/9b7d5433c7995d535aa350705fae81a19916ced5))
* integrate chapter data fetching and improve audio player functionality ([8acbced](https://github.com/MaroonBrian1928/podly_pure_podcasts_x/commit/8acbced83b25f89c0543ac1ed4eb6f3f75406d39))
* Integrate Rust sidecar for audio processing and feed generation ([b24e401](https://github.com/MaroonBrian1928/podly_pure_podcasts_x/commit/b24e401ad3c4486d6e0cf898840c6502d3e99d0d))
* introduce configurable cost rate per hour setting in app configuration. ([72c7f39](https://github.com/MaroonBrian1928/podly_pure_podcasts_x/commit/72c7f39cd251606c0f5484df15468a737b63341e))
* make env vars authoritative over database config ([9a97c51](https://github.com/MaroonBrian1928/podly_pure_podcasts_x/commit/9a97c51bd78a9888368b0d7367591fc15f65ef67)), closes [#190](https://github.com/MaroonBrian1928/podly_pure_podcasts_x/issues/190)
* reduce job status refresh interval from 3000ms to 1000ms for improved responsiveness ([a632d93](https://github.com/MaroonBrian1928/podly_pure_podcasts_x/commit/a632d9367452e65639bfaeefcc3e6745e3f03c50))
* simplify conditional checks for Docker build jobs and add variant selection logic ([c66a2ec](https://github.com/MaroonBrian1928/podly_pure_podcasts_x/commit/c66a2eccd286b8a4f92bf10f4c7e6760f8d775e0))
* Update API routes to accept GUIDs with slashes and enhance test coverage ([e441c27](https://github.com/MaroonBrian1928/podly_pure_podcasts_x/commit/e441c271d97f05f217f2d552196853c975eaee77))
* update chapter tagging work with more podcast players, implement multi-pass audio bleeping to prevent ffmpeg issues, mute audio entirely instead of duck, and add chapter duration clamping ([cb239b7](https://github.com/MaroonBrian1928/podly_pure_podcasts_x/commit/cb239b7659c4487b7a3c997d62f8b9070345f74c))


### Performance Improvements

* **feed:** drop synchronous refresh_feed from GET /feed/<id> ([bef20fd](https://github.com/MaroonBrian1928/podly_pure_podcasts_x/commit/bef20fd03bfff9597f3defe4ca4deb068b4b9ef9))
* **feed:** short-circuit unchanged feeds with ETag/Last-Modified 304s ([679694e](https://github.com/MaroonBrian1928/podly_pure_podcasts_x/commit/679694e023ffe0dd7ba6c702d26eec7b6e85a523))
