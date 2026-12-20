// Browser checks for scrolling and error handling that need no backend: the API
// is answered by route mocks. Usage: node smoke/ui-regressions.mjs <base-url>
//   npm run build && npx vite preview --port 4173   (then base-url http://127.0.0.1:4173)
import { chromium } from 'playwright';

const base = (process.argv[2] || '').replace(/\/$/, '');
if (!base) {
  console.error('Usage: node smoke/ui-regressions.mjs <base-url>');
  process.exit(2);
}

const feedFor = (id) => ({
  id,
  rss_url: 'http://mock.invalid/rss',
  title: id === 1 ? 'Mock Feed' : `Mock Feed ${id}`,
  description: 'A feed with enough episodes to scroll.',
  author: 'Mock Author',
  image_url: null,
  posts_count: 30,
  is_member: true,
  is_active_subscription: true,
  ad_detection_strategy: 'llm',
});
const feeds = Array.from({ length: 40 }, (_, i) => feedFor(i + 1));
const episodes = Array.from({ length: 30 }, (_, i) => ({
  id: i + 1,
  guid: `guid-${i + 1}`,
  title: `Episode ${i + 1}`,
  description: 'An episode description. '.repeat(20),
  release_date: '2026-10-01T00:00:00',
  duration: 1800,
  whitelisted: true,
  has_processed_audio: false,
  has_unprocessed_audio: false,
  download_url: 'http://mock.invalid/a.mp3',
  image_url: null,
  download_count: 0,
}));

const jobs = Array.from({ length: 60 }, (_, i) => ({
  job_id: `job-${i + 1}`,
  post_guid: `guid-${i + 1}`,
  post_title: `Episode ${i + 1}`,
  feed_title: 'Mock Feed',
  status: 'completed',
  priority: 0,
  step: 4,
  step_name: 'Done',
  total_steps: 4,
  progress_percentage: 100,
  created_at: '2026-10-01T00:00:00',
  started_at: '2026-10-01T00:00:00',
  completed_at: '2026-10-01T00:05:00',
  error_message: null,
}));
const searchResults = Array.from({ length: 40 }, (_, i) => ({
  title: `Search result ${i + 1}`,
  author: 'Mock Author',
  feedUrl: `http://mock.invalid/search-${i + 1}.xml`,
  artworkUrl: '',
  description: 'A search result.',
  genres: ['Mock'],
}));

const config = {
  config: {
    llm: {
      llm_api_key_preview: 'sk-…mock',
      llm_model: 'mock/model',
      openai_timeout: 300,
      openai_max_tokens: 4096,
      llm_max_concurrent_calls: 3,
      llm_max_retry_attempts: 3,
      llm_enable_token_rate_limiting: false,
      enable_boundary_refinement: true,
    },
    whisper: { whisper_type: 'test' },
    processing: { num_segments_to_input_to_prompt: 30, record_word_timestamps: true },
    output: {
      fade_ms: 3000,
      bleep_padding_start_ms: 0,
      bleep_padding_end_ms: 0,
      min_ad_segement_separation_seconds: 60,
      min_ad_segment_length_seconds: 14,
      min_confidence: 0.8,
    },
    app: {
      background_update_interval_minute: 30,
      automatically_whitelist_new_episodes: true,
      post_cleanup_retention_days: null,
      number_of_episodes_to_whitelist_from_archive_of_new_feed: 1,
      enable_public_landing_page: false,
      user_limit_total: null,
      autoprocess_on_download: true,
      cost_rate_per_hour: 0,
      whisper_cost_rate_per_hour: 0,
      ina_cost_rate_per_hour: 0,
    },
    notifications: {
      enabled: false,
      apprise_urls: [],
      notify_on_failure: true,
      notify_on_success: false,
      notify_on_rust_fallback: false,
      include_llm_explanation: false,
    },
  },
  env_overrides: {},
};

const failures = [];
const check = (ok, msg) => {
  console.log(`${ok ? 'ok  ' : 'FAIL'} ${msg}`);
  if (!ok) failures.push(msg);
};

const browser = await chromium.launch();

async function openPage(viewport) {
  const context = await browser.newContext({ viewport });
  const page = await context.newPage();
  const pageErrors = [];
  page.on('pageerror', (e) => pageErrors.push(e.message));
  // Playwright tries the most recently registered route first.
  await page.route('**/api/**', (r) => r.fulfill({ json: {} }));
  await page.route('**/api/auth/status', (r) =>
    r.fulfill({ json: { require_auth: false, landing_page_enabled: false } })
  );
  await page.route('**/feeds', (r) => r.fulfill({ json: feeds }));
  await page.route('**/api/feeds/*/posts*', (r) =>
    r.fulfill({
      json: { items: episodes, total: 30, page: 1, page_size: 30, total_pages: 1, whitelisted_total: 30 },
    })
  );
  await page.route('**/api/feeds/search*', (r) =>
    r.fulfill({ json: { results: searchResults, total: searchResults.length } })
  );
  await page.route('**/api/jobs/active*', (r) => r.fulfill({ json: jobs }));
  await page.route('**/api/config', (r) => r.fulfill({ json: config }));
  await page.route('**/api/jobs/all*', (r) => r.fulfill({ json: jobs }));
  await page.route('**/api/jobs/cleanup/preview', (r) =>
    r.fulfill({ json: { count: 0, cutoff_utc: '2026-10-01T00:00:00', retention_days: 14 } })
  );
  await page.route('**/api/job-manager/status', (r) =>
    r.fulfill({ json: { total_jobs: 0, run_id: null, queued_jobs: 0, running_jobs: 0, workers: 0 } })
  );
  return { context, page, pageErrors };
}

// Wheel over `target` and report whether `scroller` moved. The scroller must also
// be bounded: a container that grows to its content never scrolls itself, and
// overscroll-behavior on it then blocks Chrome from scrolling anything else.
async function expectWheelScrolls(page, scroller, target, label) {
  const el = scroller.first();
  const where = target ?? el;
  const box = await el.boundingBox();
  const viewport = page.viewportSize();
  const m = await el.evaluate((node) => ({ scrollHeight: node.scrollHeight, clientHeight: node.clientHeight }));
  check(
    box !== null && box.height <= viewport.height && m.scrollHeight > m.clientHeight,
    `${label}: bounded and scrollable (client ${m.clientHeight}, content ${m.scrollHeight})`
  );
  const point = await where.first().boundingBox();
  await page.mouse.move(point.x + point.width / 2, Math.min(point.y + point.height / 2, viewport.height - 20));
  await page.mouse.wheel(0, 500);
  await page.waitForTimeout(700);
  const top = await el.evaluate((node) => node.scrollTop);
  check(top > 0, `${label}: wheel scrolls it (scrollTop ${top})`);
}

// For a list inside a page that may scroll either itself or the page around it
// depending on the width: the wheel must move one of the two.
async function expectWheelScrollsOneOf(page, scrollers, target, label) {
  const point = await target.boundingBox();
  const viewport = page.viewportSize();
  await page.mouse.move(point.x + point.width / 2, Math.min(point.y + point.height / 2, viewport.height - 20));
  await page.mouse.wheel(0, 500);
  await page.waitForTimeout(700);
  const tops = await Promise.all(scrollers.map((scroller) => scroller.first().evaluate((node) => node.scrollTop)));
  check(tops.some((top) => top > 0), `${label}: wheel scrolls the list or its page (scrollTop ${tops.join(', ')})`);
}

async function scenario(name, viewport, run) {
  console.log(`\n# ${name}`);
  const { context, page, pageErrors } = await openPage(viewport);
  try {
    await run(page);
    check(pageErrors.length === 0, `${name}: no uncaught page errors${pageErrors.length ? `: ${pageErrors.join('; ')}` : ''}`);
  } catch (err) {
    failures.push(`${name}: ${err}`);
    console.error(err);
  } finally {
    await context.close();
  }
}

const settle = (page) => page.waitForTimeout(2500);
await scenario('voices queue and catalogue', { width: 1280, height: 800 }, async (page) => {
  const summary = { identity_count: 1, review_count: 0, held_count: 0, unknown_group_count: 488, unknown_voiceprint_count: 488 };
  const appearances = episodes.map((ep) => ({
    voiceprint_id: ep.id, post_title: ep.title, post_id: ep.id, feed_title: 'Mock Feed',
    feed_id: 1, speaker_label: 'Host', talk_seconds: 30, match_status: 'verified', match_score: null, release_date: null,
  }));
  const identities = [{ id: 1, name: 'Host', appearance_count: 30, feed_count: 1, total_talk_seconds: 900, appearances }];
  let polls = 0;
  let queueCalls = 0;
  await page.route('**/api/voices/backfill', (route) => {
    polls++;
    return route.fulfill({ json: {
      running: polls < 3, done: Math.min(polls, 3), total: 3, failed: 0, skipped: {},
    } });
  });
  let catalogueCalls = 0;
  let clipCalls = 0;
  await page.route('**/api/voices', (route) => {
    catalogueCalls++;
    return route.fulfill({ json: { identities, feeds: [], summary } });
  });
  await page.route('**/api/voices/review-queue*', (route) => {
    const params = new URL(route.request().url()).searchParams;
    const section = params.get('section');
    const offset = Number(params.get('offset'));
    const counts = { suggestions: 0, low_confidence: 0, held: 0, recurring: 488, guests: 0, short: 0 };
    const feeds = [{ id: 1, title: 'Mock Feed' }];
    let cards = [];
    if (section === 'recurring') {
      queueCalls++;
      cards = Array.from({ length: Number(params.get('limit')) }, (_, i) => ({
        card_id: `unknown-${offset + i + 1}`, kind: 'unknown_group', group_number: offset + i + 1,
        voiceprint_ids: [offset + i + 1], appearances: [appearances[i]], episode_count: 2, clips: null,
      }));
    }
    return route.fulfill({ json: { section, cards, counts, summary, feeds, identities, threshold: 0.8 } });
  });
  await page.route('**/api/voices/voiceprints/*/clips', (route) => {
    clipCalls++;
    return route.fulfill({ json: { voiceprint_id: 1, clips: [] } });
  });
  await page.goto(`${base}/voices`);
  const listen = page.getByRole('button', { name: /^Play Host in / });
  await listen.first().waitFor();
  check(await listen.count() === 20 && !clipCalls && !catalogueCalls, 'only the first page loads');
  await page.getByText(/backfill 2\/3/).waitFor();
  const refreshed = page.waitForResponse((r) => r.url().includes('/api/voices/review-queue'));
  await page.getByText(/backfill \d+\/3/).waitFor({ state: 'detached' });
  await refreshed;
  check(queueCalls === 2 && !catalogueCalls, 'backfill refreshes only the queue on completion');
  await listen.first().click();
  await page.getByText(/No playable clip for this speaker/).waitFor();
  check(clipCalls === 1, 'clips load on request');
  await page.route('**/api/voices/assign', (route) => route.fulfill({
    status: 409,
    json: {
      error: 'same_post_conflict',
      conflicts: [{
        post_id: 1, post_title: 'Episode 1', feed_title: 'Mock Feed', release_date: null,
        voiceprints: [{ ...appearances[0], identity_name: 'Manny', requested: true, match_status: 'verified' }],
      }],
    },
  }));
  await page.getByRole('button', { name: 'Name', exact: true }).first().click();
  const nameInput = page.getByRole('combobox', { name: 'Speaker name' }).first();
  await nameInput.fill('Manny');
  await page.getByRole('button', { name: 'Assign', exact: true }).first().click();
  await page.getByText('Manny would have more than one voice in these episodes.').waitFor();
  check(await page.getByLabel('Same person').count() === 1, 'conflict panel offers a per-episode confirmation');
  await page.getByRole('button', { name: 'Cancel' }).click();
  check(await nameInput.inputValue() === 'Manny', 'cancelling the conflict keeps the typed name');
  check(await page.getByRole('combobox', { name: 'Show' }).count() === 1, 'queue has a show filter');
  check(await page.getByRole('button', { name: /^Short one-off voices \(0\)$/ }).getAttribute('aria-expanded') === 'false', 'short voices start collapsed');
  check(await page.getByRole('heading', { name: 'Recurring voices (488)' }).count() === 1, 'recurring heading carries its count');
  await page.getByRole('button', { name: 'Next', exact: true }).click();
  await page.getByText(/21–40 of \d+/).first().waitFor();
  await page.getByRole('button', { name: 'Catalogue (1)' }).click();
  await page.getByText('Show all 30 appearances').waitFor();
  check(await listen.count() === 10, 'catalogue starts collapsed');
  await page.getByText('Show all 30 appearances').click();
  check(await listen.count() === 30, 'all appearances expand');
  await page.setViewportSize({ width: 390, height: 700 });
  check(await page.getByText('Episode 30', { exact: true }).count() === 1, 'phone mounts one list');
});

const openFeed = async (page, title = 'Mock Feed') => {
  await page.goto(`${base}/`);
  await page.getByRole('button', { name: new RegExp(`^${title}`) }).first().click().catch(() => page.getByText(title, { exact: true }).first().click());
  await page.getByText('Episode 5', { exact: true }).waitFor({ timeout: 15000 });
  await settle(page);
};

await scenario('feed pane and error handling (desktop)', { width: 1280, height: 800 }, async (page) => {
  await openFeed(page);
  await expectWheelScrolls(page, page.locator('.overscroll-contain'), page.getByText('Episode 5', { exact: true }), 'feed pane');

  // A ResizeObserver loop notice is not an error worth a Troubleshooting popup.
  await page.evaluate(() => {
    window.dispatchEvent(
      new ErrorEvent('error', { message: 'ResizeObserver loop completed with undelivered notifications.' })
    );
    window.dispatchEvent(new ErrorEvent('error', { message: 'ResizeObserver loop limit exceeded' }));
  });
  await page.waitForTimeout(500);
  check(
    (await page.getByRole('heading', { name: 'Troubleshooting' }).count()) === 0,
    'ResizeObserver loop notices do not open the Troubleshooting popup'
  );

  // A genuine error still does, and its entry list scrolls once it is long.
  await page.evaluate(() => {
    for (let i = 0; i < 80; i += 1) console.log(`diagnostic entry ${i}`);
    window.dispatchEvent(new ErrorEvent('error', { message: 'Something actually broke' }));
  });
  const opened = await page
    .getByRole('heading', { name: 'Troubleshooting' })
    .waitFor({ timeout: 5000 })
    .then(() => true, () => false);
  check(opened, 'a genuine error still opens the Troubleshooting popup');
  if (opened) {
    await expectWheelScrolls(page, page.locator('.max-h-\\[45vh\\].overflow-auto'), null, 'diagnostics entries');
  }
});

await scenario('feed list (desktop)', { width: 1280, height: 800 }, async (page) => {
  await page.goto(`${base}/`);
  await page.getByText('Mock Feed 12', { exact: true }).first().waitFor({ timeout: 15000 });
  await settle(page);
  await expectWheelScrolls(page, page.locator('.overflow-y-auto.h-full.pb-20'), page.getByText('Mock Feed 12', { exact: true }).first(), 'feed list');
});

await scenario('feed settings modal on a short screen', { width: 1280, height: 520 }, async (page) => {
  await openFeed(page);
  await page.getByRole('button', { name: 'Feed settings' }).click();
  await page.getByRole('heading', { name: /settings/i }).first().waitFor({ timeout: 5000 });
  await page.waitForTimeout(800);
  await expectWheelScrolls(page, page.locator('.overscroll-contain').last(), null, 'feed settings body');
});

await scenario('add feed modal (desktop)', { width: 1280, height: 600 }, async (page) => {
  await page.goto(`${base}/`);
  await page.getByRole('button', { name: /add feed/i }).first().click();
  await page.locator('#search-term').fill('mock');
  await page.getByText('Search result 3', { exact: true }).waitFor({ timeout: 10000 });
  await page.waitForTimeout(800);
  await expectWheelScrolls(page, page.locator('ul.overflow-y-auto'), null, 'search results');
});

await scenario('jobs page (desktop)', { width: 1280, height: 600 }, async (page) => {
  await page.goto(`${base}/`);
  await page.getByRole('link', { name: 'Jobs' }).first().click();
  await page.getByText('Episode 4', { exact: true }).first().waitFor({ timeout: 15000 });
  await settle(page);
  await expectWheelScrolls(page, page.locator('main'), page.getByText('Episode 4', { exact: true }).first(), 'jobs page');
});

await scenario('config page (desktop)', { width: 1280, height: 400 }, async (page) => {
  await page.goto(`${base}/`);
  await page.getByRole('link', { name: 'Settings' }).first().click();
  await settle(page);
  await expectWheelScrolls(page, page.locator('main'), null, 'config page');
});

await scenario('feed panel (phone)', { width: 390, height: 700 }, async (page) => {
  await page.goto(`${base}/`);
  await page.getByText('Mock Feed 12', { exact: true }).first().waitFor({ timeout: 15000 });
  await settle(page);
  await expectWheelScrollsOneOf(
    page,
    [page.locator('.overflow-y-auto.h-full.pb-20'), page.locator('main')],
    page.getByText('Mock Feed 12', { exact: true }).first(),
    'feed list (phone)'
  );
  await page.getByText('Mock Feed 12', { exact: true }).first().click();
  await page.getByText('Episode 5', { exact: true }).waitFor({ timeout: 15000 });
  await settle(page);
  await expectWheelScrolls(page, page.locator('.overscroll-contain'), page.getByText('Episode 5', { exact: true }), 'feed pane (phone)');
});

await scenario('episode deep link (desktop)', { width: 1280, height: 700 }, async (page) => {
  const total = 60;
  const all = Array.from({ length: total }, (_, i) => ({ ...episodes[0], id: i + 1, guid: `deep-${i + 1}`, title: `Deep episode ${i + 1}` }));
  await page.route('**/api/feeds/*/posts*', (r) => {
    const url = new URL(r.request().url());
    const pg = Number(url.searchParams.get('page') || 1);
    r.fulfill({
      json: {
        items: all.slice((pg - 1) * 25, pg * 25),
        total,
        page: pg,
        page_size: 25,
        total_pages: 3,
        whitelisted_total: total,
      },
    });
  });
  await page.goto(`${base}/`);
  await page.getByText('Mock Feed 12', { exact: true }).first().waitFor({ timeout: 15000 });
  // The dev server proxies direct loads of /feeds/*, so enter the route client-side.
  await page.evaluate((p) => {
    window.history.pushState({}, '', p);
    window.dispatchEvent(new PopStateEvent('popstate'));
  }, '/feeds/1?episode=deep-60');
  const row = page.locator('#episode-deep-60');
  await row.waitFor({ timeout: 15000 });
  const ringed = await page
    .waitForFunction(
      (id) => document.getElementById(id)?.getAnimations().some((a) => a.effect?.getKeyframes().some((k) => k.boxShadow)),
      'episode-deep-60',
      { timeout: 5000 }
    )
    .then(() => true, () => false);
  await page.waitForTimeout(300);
  const box = await row.boundingBox();
  const viewport = page.viewportSize();
  check(box !== null && box.y >= 0 && box.y + box.height <= viewport.height, 'deep link: episode from page 3 is in view');
  check(ringed, 'deep link: episode row is highlighted');
  check(!page.url().includes('episode='), 'deep link: param cleared from the URL');
});

await scenario('episode deep link to a missing episode', { width: 1280, height: 700 }, async (page) => {
  await page.goto(`${base}/`);
  await page.getByText('Mock Feed 12', { exact: true }).first().waitFor({ timeout: 15000 });
  // The dev server proxies direct loads of /feeds/*, so enter the route client-side.
  await page.evaluate((p) => {
    window.history.pushState({}, '', p);
    window.dispatchEvent(new PopStateEvent('popstate'));
  }, '/feeds/1?episode=nope');
  await page.getByText('Episode not found in this feed').waitFor({ timeout: 15000 });
  check(true, 'deep link: missing episode shows a notice');
});

await browser.close();

if (failures.length) {
  console.error(`\n${failures.length} check(s) failed`);
  process.exit(1);
}
