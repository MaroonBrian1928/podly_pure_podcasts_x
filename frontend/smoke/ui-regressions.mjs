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
      original_audio_retention_days: 0,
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
  await page.route('**/api/jobs/failed/count', (r) =>
    r.fulfill({ json: { count: 0 } })
  );
  await page.route('**/api/jobs/failed?*', (r) =>
    r.fulfill({ json: { items: [], total: 0, limit: 50, offset: 0 } })
  );
  await page.route('**/api/jobs/cleanup/preview', (r) =>
    r.fulfill({ json: { count: 0, cutoff_utc: '2026-10-01T00:00:00', retention_days: 14 } })
  );
  await page.route('**/api/job-manager/status', (r) =>
    r.fulfill({
      json: {
        run: null,
      },
    })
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
  check(await page.getByRole('button', { name: /^Short voices \(0\)$/ }).getAttribute('aria-expanded') === 'false', 'short voices start collapsed');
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

// A stateful review queue: `left` holds the voices the server no longer lists.
async function mockVoices(page, { total = 45, onAssign = () => null, identities = [], feeds = [] } = {}) {
  const left = new Set();
  const state = { left, queueCalls: 0, assigns: [], holds: [], rejects: [], merges: [] };
  const voice = (id) => ({
    voiceprint_id: id, post_title: `Voice ${String(id).padStart(2, '0')}`, post_id: id, post_guid: `voice-${id}`,
    feed_title: 'Mock Feed', feed_id: 1, speaker_label: 'Host', talk_seconds: 30,
    match_status: null, match_score: null, release_date: null,
  });
  const summary = { identity_count: identities.length, review_count: 0, held_count: 0, unknown_group_count: total, unknown_voiceprint_count: total };
  await page.route('**/api/voices/backfill', (route) =>
    route.fulfill({ json: { running: false, done: 0, total: 0, failed: 0, skipped: {} } })
  );
  await page.route('**/api/voices', (route) => route.fulfill({ json: { identities, feeds, summary } }));
  await page.route('**/api/voices/review-queue*', (route) => {
    const params = new URL(route.request().url()).searchParams;
    const section = params.get('section');
    const offset = Number(params.get('offset'));
    const open = Array.from({ length: total }, (_, i) => i + 1).filter((id) => !left.has(id));
    const counts = { suggestions: 0, low_confidence: 0, held: 0, recurring: open.length, guests: 0, short: 0 };
    let cards = [];
    if (section === 'recurring') {
      state.queueCalls++;
      cards = open.slice(offset, offset + Number(params.get('limit'))).map((id) => ({
        card_id: `unknown-${id}`, kind: 'unknown_group', group_number: id, voiceprint_ids: [id, id + 1000],
        appearances: [voice(id)], episode_count: 2, clips: null,
      }));
    }
    return route.fulfill({ json: { section, cards, counts, summary, feeds: [], identities, threshold: 0.8 } });
  });
  // One conflicting episode per id; the requested voice is the card's second one.
  const conflict = (postIds, requested) => ({
    status: 409,
    json: {
      error: 'same_post_conflict',
      conflicts: postIds.map((id) => ({
        post_id: id, post_title: `Conflict ${id}`, feed_title: 'Mock Feed', release_date: null,
        voiceprints: [{ ...voice(requested), identity_name: null, requested: true }],
      })),
    },
  });
  await page.route('**/api/voices/assign', (route) => {
    const body = route.request().postDataJSON();
    state.assigns.push(body);
    const conflicts = onAssign(body, left);
    if (conflicts?.length) return route.fulfill(conflict(conflicts, body.voiceprint_ids.at(-1)));
    return route.fulfill({
      json: { identity_id: 1, identity_name: body.name, updated: 1, match_summary: { matched: 0, auto: 0, review: 0, unknown: 0 } },
    });
  });
  await page.route('**/api/voices/identities/merge', (route) => {
    const body = route.request().postDataJSON();
    state.merges.push(body);
    const open = [901, 902].filter((id) => !(body.allow_same_post_ids ?? []).includes(id));
    return route.fulfill(open.length ? conflict(open, 1) : { json: { reassigned: 1 } });
  });
  await page.route('**/api/voices/hold', (route) => {
    state.holds.push(route.request().postDataJSON());
    return route.fulfill({ json: { held: 1 } });
  });
  await page.route('**/api/voices/reject', (route) => {
    state.rejects.push(route.request().postDataJSON());
    return route.fulfill({ json: { updated: 1 } });
  });
  return state;
}

const voiceRow = (page, id) => page.locator('li').filter({ has: page.getByRole('link', { name: `Voice ${String(id).padStart(2, '0')}`, exact: true }) }).first();
const voiceTitles = (page) => page.getByRole('link', { name: /^Voice \d+$/ }).allTextContents();

async function openNameForm(page, id, name) {
  const row = voiceRow(page, id);
  await row.getByRole('button', { name: 'Name', exact: true }).click();
  await row.getByRole('combobox', { name: 'Speaker name' }).fill(name);
  return row;
}

async function nameVoice(page, id, name) {
  const row = await openNameForm(page, id, name);
  await row.getByRole('button', { name: 'Assign', exact: true }).click();
  await row.getByText(`Named ${name}`).waitFor({ timeout: 5000 });
}

async function nextVoicesPage(page, expectedFirst) {
  await page.getByRole('button', { name: 'Next', exact: true }).click({ timeout: 5000 });
  await voiceRow(page, expectedFirst).waitFor({ timeout: 5000 }).catch(() => {});
  await page.waitForTimeout(300);
  return voiceTitles(page);
}

await scenario('voices paging after handling cards', { width: 1280, height: 800 }, async (page) => {
  // "Stays" leaves the card listed; "Rematch" also takes other voices with it.
  await mockVoices(page, {
    onAssign: ({ voiceprint_ids: [id], name }, left) => {
      if (name !== 'Stays') left.add(id);
      if (name === 'Rematch') for (const other of [4, 5, 6, 7, 8, ...Array.from({ length: 20 }, (_, i) => i + 21)]) left.add(other);
    },
  });
  await page.goto(`${base}/voices`);
  await voiceRow(page, 1).waitFor();
  await nameVoice(page, 1, 'Manny');
  await nameVoice(page, 2, 'Stays');
  await nameVoice(page, 3, 'Manny');
  check((await voiceTitles(page)).length === 20, 'handled cards stay in place');
  let titles = await nextVoicesPage(page, 21);
  check(titles[0] === 'Voice 21' && titles.length === 20, `Next starts at the first unseen voice (${titles[0]})`);
  await nameVoice(page, 21, 'Rematch');
  titles = await nextVoicesPage(page, 41);
  check(titles.join() === 'Voice 41,Voice 42,Voice 43,Voice 44,Voice 45', `Next finds voices that moved to an earlier page (${titles.join()})`);
  check(await page.getByRole('button', { name: 'Next', exact: true }).isDisabled(), 'Next stops at the last voice');
});

await scenario('voices paging when handling shrinks the list to one page', { width: 1280, height: 800 }, async (page) => {
  await mockVoices(page, { total: 22, onAssign: ({ voiceprint_ids: [id] }, left) => { left.add(id); } });
  await page.goto(`${base}/voices`);
  await voiceRow(page, 1).waitFor();
  await nameVoice(page, 1, 'Manny');
  await nameVoice(page, 2, 'Manny');
  await page.getByRole('heading', { name: 'Recurring voices (20)' }).waitFor();
  const titles = await nextVoicesPage(page, 21);
  check(titles.join() === 'Voice 21,Voice 22', `Next still reaches the last voices (${titles.join()})`);
});

await scenario('voices queue keeps handled rows on focus and reconnect', { width: 1280, height: 800 }, async (page) => {
  const state = await mockVoices(page, { onAssign: ({ voiceprint_ids: [id] }, left) => { left.add(id); } });
  await page.goto(`${base}/voices`);
  await voiceRow(page, 1).waitFor();
  await nameVoice(page, 1, 'Manny');
  const calls = state.queueCalls;
  await page.evaluate(() => {
    window.dispatchEvent(new Event('visibilitychange'));
    window.dispatchEvent(new Event('offline'));
    window.dispatchEvent(new Event('online'));
  });
  await page.waitForTimeout(700);
  check(state.queueCalls === calls && await voiceRow(page, 1).count() === 1, 'focus and reconnect leave the open list alone');
  await page.getByRole('button', { name: 'Refresh (1 done)' }).click();
  await voiceRow(page, 1).waitFor({ state: 'detached', timeout: 5000 });
  check(state.queueCalls === calls + 1, 'Refresh reloads the list');
});

await scenario('voices same-person approvals add up', { width: 1280, height: 800 }, async (page) => {
  const state = await mockVoices(page, {
    onAssign: ({ voiceprint_ids, allow_same_post_ids: allowed = [] }) =>
      voiceprint_ids.length > 1 ? [901, 902].filter((id) => !allowed.includes(id)) : null,
  });
  const allowed = () => (state.assigns.at(-1).allow_same_post_ids ?? []).join();
  const approveFirst = async (row) => {
    await row.getByLabel('Same person').first().check({ timeout: 5000 });
    await row.getByRole('button', { name: 'Assign anyway (1)' }).click();
    await row.getByRole('link', { name: 'Conflict 901' }).waitFor({ state: 'detached', timeout: 5000 }).catch(() => {});
    await page.waitForTimeout(300);
  };
  await page.goto(`${base}/voices`);
  await voiceRow(page, 1).waitFor();
  let row = await openNameForm(page, 1, 'Manny');
  const submit = () => row.getByRole('button', { name: 'Assign', exact: true }).click();
  await submit();
  await approveFirst(row);
  check(allowed() === '901', 'the first approval is sent');
  await approveFirst(row);
  check(allowed() === '901,902', `a second approval keeps the first (${allowed()})`);
  row = await openNameForm(page, 2, 'Manny');
  await submit();
  await approveFirst(row);
  await row.getByRole('button', { name: 'Skip these episodes' }).click();
  await row.getByText('Named Manny').waitFor({ timeout: 5000 });
  check(allowed() === '901' && state.assigns.at(-1).voiceprint_ids.join() === '2', `skipping keeps earlier approvals (${allowed()})`);
  row = await openNameForm(page, 3, 'Manny');
  await submit();
  await approveFirst(row);
  await row.getByRole('button', { name: 'Cancel' }).click();
  await submit();
  await row.getByLabel('Same person').first().waitFor({ timeout: 5000 });
  check(allowed() === '', 'cancelling clears the approvals');
  await approveFirst(row);
  await row.getByRole('combobox', { name: 'Speaker name' }).fill('Noah');
  await submit();
  await row.getByText('Noah would have more than one voice in these episodes.').waitFor({ timeout: 5000 });
  check(allowed() === '', 'another name clears the approvals');
});

await scenario('voices naming matches an existing person in any case', { width: 1280, height: 800 }, async (page) => {
  const state = await mockVoices(page, {
    identities: [{ id: 1, name: 'Manny', appearance_count: 0, feed_count: 0, total_talk_seconds: 0, appearances: [] }],
  });
  await page.goto(`${base}/voices`);
  await voiceRow(page, 1).waitFor();
  const row = await openNameForm(page, 1, 'manny');
  await row.getByRole('button', { name: 'Assign', exact: true }).click();
  await row.getByText(/^Named manny$/i).waitFor({ timeout: 5000 });
  check(state.assigns.at(-1).name === 'Manny', `the existing spelling is sent (${state.assigns.at(-1).name})`);
});

await scenario('voices catalogue merge and removal', { width: 1280, height: 800 }, async (page) => {
  const appearance = (id, status) => ({
    voiceprint_id: id, post_title: `Voice ${id}`, post_id: id, post_guid: `voice-${id}`, feed_title: 'Mock Feed',
    feed_id: 1, speaker_label: 'Host', talk_seconds: 30, match_status: status, match_score: null, release_date: null,
  });
  const person = (id, name, appearances) => ({ id, name, appearance_count: appearances.length, feed_count: 1, total_talk_seconds: 60, appearances });
  const state = await mockVoices(page, {
    identities: [person(1, 'Manny', [appearance(11, 'auto'), appearance(12, 'verified')]), person(2, 'Noah', []), person(3, 'Rhea', [])],
  });
  await page.goto(`${base}/voices`);
  await page.getByRole('button', { name: 'Catalogue (3)' }).click();
  const remove = page.getByRole('button', { name: 'Not this person' });
  await remove.first().click();
  await page.waitForTimeout(500);
  await remove.nth(1).click();
  await page.waitForTimeout(500);
  check(
    state.holds.map((body) => body.voiceprint_ids.join()).join() === '11,12' && state.rejects.length === 0,
    'removing a name holds auto and verified matches'
  );

  const allowed = () => (state.merges.at(-1).allow_same_post_ids ?? []).join();
  const approveFirst = async () => {
    await page.getByLabel('Same person').first().check({ timeout: 5000 });
    await page.getByRole('button', { name: 'Assign anyway (1)' }).click();
    await page.waitForTimeout(500);
  };
  const target = page.getByRole('combobox').filter({ hasText: 'Select target identity' });
  await page.getByRole('button', { name: 'Merge', exact: true }).first().click();
  await target.selectOption('2');
  await page.getByRole('button', { name: 'Merge identities' }).click();
  await approveFirst();
  await target.selectOption('3');
  await page.getByRole('button', { name: 'Merge identities' }).click();
  await page.getByLabel('Same person').first().waitFor({ timeout: 5000 });
  check(allowed() === '', 'another merge target clears the approvals');
  await approveFirst();
  await approveFirst();
  check(allowed() === '901,902', `merge approvals add up (${allowed()})`);
});

const personDetail = (name) => ({
  identity: { identity_id: 1, name },
  appearances: [],
  analytics: {
    totals: { episodes: 1, feeds: 1, speaking_seconds: 60, removed_seconds: 0, removed_known_episodes: 0, removed_share: null },
    by_month: [],
    co_speakers: [],
    coverage: { processed_episodes: 1, episodes_with_voices: 1 },
  },
});

await scenario('voices clip cancelled while loading', { width: 1280, height: 800 }, async (page) => {
  // A silent 60 s WAV: 8-bit mono at 8 kHz.
  const samples = 60 * 8000;
  const wav = Buffer.alloc(44 + samples, 128);
  wav.write('RIFF', 0);
  wav.writeUInt32LE(36 + samples, 4);
  wav.write('WAVEfmt ', 8);
  wav.writeUInt32LE(16, 16);
  wav.writeUInt16LE(1, 20);
  wav.writeUInt16LE(1, 22);
  wav.writeUInt32LE(8000, 24);
  wav.writeUInt32LE(8000, 28);
  wav.writeUInt16LE(1, 32);
  wav.writeUInt16LE(8, 34);
  wav.write('data', 36);
  wav.writeUInt32LE(samples, 40);

  await page.addInitScript(() => {
    window.plays = [];
    const play = HTMLMediaElement.prototype.play;
    HTMLMediaElement.prototype.play = function () {
      window.audio = this;
      window.plays.push(`${new URL(this.src).pathname}@${this.currentTime}`);
      return play.call(this);
    };
  });
  const appearances = [3, 7].map((id) => ({
    voiceprint_id: id, post_title: `Voice 0${id}`, post_id: id, post_guid: `voice-${id}`, feed_title: 'Mock Feed',
    feed_id: 1, speaker_label: 'Host', talk_seconds: 30, match_status: 'verified', match_score: null, release_date: null,
  }));
  await mockVoices(page, {
    identities: [{ id: 1, name: 'Host', appearance_count: 2, feed_count: 1, total_talk_seconds: 60, appearances }],
    feeds: [{ id: 2, title: 'Other Feed', voice_count: 0, identities: [] }],
  });
  const heldClips = [];
  await page.route('**/api/voices/voiceprints/*/clips', async (route) => {
    const id = Number(route.request().url().match(/voiceprints\/(\d+)/)[1]);
    if (id === 3 || id === 4) await new Promise((resolve) => heldClips.push(resolve));
    return route.fulfill({ json: { voiceprint_id: id, clips: [{
      post_id: id, post_guid: `voice-${id}`, post_title: `Voice ${id}`, feed_title: 'Mock Feed',
      speaker_label: 'Host', original_start: 30, original_end: 40, processed_start: 30, processed_end: 40,
      duration_seconds: 10, text: `Clip ${id}`, audio_url: `/api/mock-audio/${id}.wav`, audio_available: true,
    }] } }).catch(() => {});
  });
  let held = [];
  let holding = true;
  await page.route('**/api/mock-audio/*', async (route) => {
    if (holding) await new Promise((resolve) => held.push(resolve));
    // The browser drops the request itself when the clip is cancelled.
    const from = Number(/bytes=(\d+)/.exec(route.request().headers().range ?? '')?.[1] ?? 0);
    await route.fulfill({
      status: 206,
      contentType: 'audio/wav',
      headers: { 'Accept-Ranges': 'bytes', 'Content-Range': `bytes ${from}-${wav.length - 1}/${wav.length}` },
      body: wav.subarray(from),
    }).catch(() => {});
  });
  const release = async () => {
    holding = false;
    held.forEach((resolve) => resolve());
    held = [];
    await page.waitForTimeout(1000);
  };
  const plays = () => page.evaluate(() => window.plays.splice(0));
  const toasts = () => page.getByText(/Could not play|Browser blocked/).count();
  const button = (n) => voiceRow(page, n).getByRole('button', { name: /^(Play|Pause) / });
  const pausing = (n) => voiceRow(page, n).getByRole('button', { name: /^Pause / }).waitFor({ timeout: 5000 });
  const clickAndHold = async (n) => {
    holding = true;
    const requested = page.waitForRequest(`**/api/mock-audio/${n}.wav`);
    await button(n).click();
    await requested;
  };
  const requestClips = async (n) => {
    const requested = page.waitForRequest(`**/api/voices/voiceprints/${n}/clips`);
    await button(n).click();
    await requested;
  };
  const releaseClips = async () => {
    heldClips.splice(0).forEach((resolve) => resolve());
    await page.waitForTimeout(1000);
  };
  const turnPage = async (name, first) => {
    await page.getByRole('button', { name, exact: true }).click();
    await voiceRow(page, first).waitFor();
  };

  await page.goto(`${base}/voices`);
  await voiceRow(page, 1).waitFor();
  await clickAndHold(1);
  await turnPage('Next', 21);
  await release();
  check((await plays()).length === 0 && await toasts() === 0, 'a clip stopped while loading stays silent');

  await turnPage('Previous', 1);
  await button(1).click();
  await pausing(1);
  check((await plays()).join() === '/api/mock-audio/1.wav@30', 'the stopped clip plays again from its start');
  await button(1).click();

  await clickAndHold(2);
  await button(1).click();
  await release();
  check((await plays()).join() === '/api/mock-audio/1.wav@30' && await toasts() === 0, 'only the last clip clicked plays');

  await requestClips(4);
  await button(2).click();
  await pausing(2);
  await releaseClips();
  check((await plays()).join() === '/api/mock-audio/2.wav@30', 'a slow clip lookup does not replace a newer clip');

  await requestClips(3);
  await turnPage('Next', 21);
  await releaseClips();
  check((await plays()).length === 0 && await toasts() === 0, 'a clip looked up after turning the page stays silent');

  const paused = () => page.evaluate(() => window.audio.paused);
  const openTab = async (name, first) => {
    await page.getByRole('button', { name }).click();
    await voiceRow(page, first).waitFor();
  };
  const voiceSearch = page.getByPlaceholder('Search voices or episodes…');

  await turnPage('Previous', 1);
  await clickAndHold(6);
  await openTab(/^Catalogue/, 7);
  await release();
  check((await plays()).length === 0 && await toasts() === 0, 'switching the Voices tab cancels a loading clip');

  await button(7).click();
  await pausing(7);
  await openTab(/^Review Queue/, 1);
  check(await paused(), 'switching the Voices tab stops playback');

  await openTab(/^Catalogue/, 7);
  await plays();
  await requestClips(3);
  await voiceSearch.fill('Voice');
  await releaseClips();
  check((await plays()).length === 0 && await toasts() === 0, 'searching the catalogue cancels a clip lookup');

  await button(7).click();
  await pausing(7);
  await voiceSearch.fill('');
  check(await paused(), 'clearing the catalogue search stops playback');

  const showFilter = page.getByLabel('Filter by show');
  await button(7).click();
  await pausing(7);
  await showFilter.selectOption('2');
  check(await paused(), 'filtering the catalogue by show stops playback');

  await showFilter.selectOption('');
  await button(7).click();
  await pausing(7);
  await page.getByRole('button', { name: 'By Show', exact: true }).click();
  check(await paused(), 'changing the catalogue view stops playback');
  await page.getByRole('button', { name: 'By Identity', exact: true }).click();

  await page.route('**/api/people/1?*', (route) => route.fulfill({ json: personDetail('Host') }));
  await page.route('**/api/people/1/speech?*', (route) => route.fulfill({ json: {
    truncated: false,
    results: [{
      post_id: 8, post_guid: 'voice-8', post_title: 'Voice 08', feed_id: 1, feed_title: 'Mock Feed', release_date: null,
      segment_id: 80, text: 'hello there', original_start: 31, original_end: 40, processed_start: 31, processed_end: 40,
      cut: false, audio_url: '/api/mock-audio/8.wav', approximate: false,
    }],
  } }));
  await page.goto(`${base}/people/1`);
  const speechSearch = page.getByLabel('Search transcripts');
  const playLine = page.getByRole('button', { name: 'Play', exact: true });
  await speechSearch.fill('hello');
  await playLine.waitFor();
  holding = true;
  const lineRequested = page.waitForRequest('**/api/mock-audio/8.wav');
  await playLine.click();
  await lineRequested;
  await speechSearch.fill('hello t');
  await release();
  check((await plays()).length === 0 && await toasts() === 0, 'changing a transcript search cancels a loading clip');

  await playLine.click();
  await page.getByRole('button', { name: 'Pause', exact: true }).waitFor({ timeout: 5000 });
  await page.getByRole('button', { name: 'Clear', exact: true }).click();
  check(await paused(), 'clearing a transcript search stops playback');

  await page.goto(`${base}/voices`);
  await voiceRow(page, 5).waitFor();
  await clickAndHold(5);
  await page.getByRole('link', { name: 'Jobs' }).first().click();
  await page.waitForURL('**/jobs');
  await release();
  check((await plays()).length === 0 && await toasts() === 0, 'leaving the page cancels a loading clip');
});

await scenario('cached data does not outlive the account', { width: 1280, height: 800 }, async (page) => {
  const accounts = {
    alice: { id: 1, username: 'alice', role: 'admin' },
    bob: { id: 2, username: 'bob', role: 'user' },
    carol: { id: 3, username: 'carol', role: 'admin' },
  };
  let current = accounts.alice;
  let held = null;
  await page.route('**/api/auth/status', (r) =>
    r.fulfill({ json: { require_auth: true, landing_page_enabled: false, show_discord_integration: false } })
  );
  await page.route('**/api/auth/me', (r) =>
    r.fulfill(current ? { json: { user: current } } : { status: 401, json: { error: 'Authentication required.' } })
  );
  await page.route('**/api/auth/login', (r) => {
    current = accounts[r.request().postDataJSON().username];
    return r.fulfill({ json: { user: current } });
  });
  await page.route('**/api/auth/logout', (r) => r.fulfill({ json: { status: 'ok' } }));
  await page.route('**/api/auth/change-password', (r) => r.fulfill({ json: { status: 'ok' } }));
  await page.route('**/api/auth/users', (r) => r.fulfill({ json: { users: [] } }));
  await page.route('**/api/people?*', async (r) => {
    const name = `Known to ${current?.username}`;
    if (held) await new Promise((resolve) => held.push(resolve));
    return r.fulfill({ json: { people: [{
      identity_id: 1, name, episode_count: 1, feed_count: 1, speaking_seconds: 60, last_appearance: null,
    }] } }).catch(() => {});
  });

  // Opens People while its response is held, so only cached names can show.
  const cachedNames = async () => {
    held = [];
    const requested = page.waitForRequest('**/api/people?*');
    await page.getByRole('link', { name: 'People', exact: true }).first().click();
    await requested;
    await page.waitForTimeout(500);
    const names = await page.getByText(/^Known to /).allTextContents();
    held.forEach((resolve) => resolve());
    held = null;
    await page.getByText(`Known to ${current.username}`).waitFor({ timeout: 5000 });
    return names.join();
  };
  // Changing the password makes the app read the signed-in user again.
  const changePassword = async () => {
    await page.getByRole('link', { name: 'Settings', exact: true }).first().click();
    await page.getByRole('button', { name: 'Users', exact: true }).first().click();
    await page.getByLabel('Current password').fill('old');
    await page.getByLabel('New password', { exact: true }).fill('new');
    await page.getByLabel('Confirm new password').fill('new');
    const refreshed = page.waitForResponse('**/api/auth/me');
    await page.getByRole('button', { name: 'Change password' }).click();
    await refreshed;
    await page.waitForTimeout(500);
  };
  const signIn = async (username) => {
    await page.getByLabel('Username').fill(username);
    await page.getByLabel('Password').fill('secret');
    await page.locator('button[type=submit]').click();
    await page.getByRole('link', { name: 'People', exact: true }).first().waitFor();
  };

  await page.goto(`${base}/people`);
  await page.getByText('Known to alice').waitFor();
  await changePassword();
  check(await cachedNames() === 'Known to alice', 'refreshing the same user keeps the cache');

  current = accounts.carol;
  await changePassword();
  check(await cachedNames() === '', 'a different signed-in user starts with an empty cache');

  current = null;
  await changePassword();
  await signIn('bob');
  check(await cachedNames() === '', 'an expired session leaves nothing for the next user');

  await page.getByRole('button', { name: 'Logout' }).first().click();
  await signIn('alice');
  check(await cachedNames() === '', 'logging out leaves nothing for the next user');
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

await scenario('jobs page needs attention long error', { width: 1280, height: 720 }, async (page) => {
  // A crashed job keeps the whole error in step_name, often one unbroken string.
  const crash = `Unexpected error: ${'[b1][b2][b3]'.repeat(200)}`;
  const item = {
    job_id: 'crash-1', post_guid: 'guid-crash', post_id: 103, post_title: 'Crashed Episode', feed_id: 1, feed_title: 'Mock Feed',
    status: 'failed', step: 0, step_name: crash, total_steps: 4, progress_percentage: 0, created_at: '2026-10-01T10:00:00',
    started_at: null, completed_at: null, failed_at: '2026-10-01T10:05:00', error_message: crash, attempt_count: 1,
  };
  await page.route('**/api/jobs/failed?*', (r) => r.fulfill({ json: { items: [item], total: 1, limit: 50, offset: 0 } }));
  await page.route('**/api/jobs/failed/count', (r) => r.fulfill({ json: { count: 1 } }));
  await page.goto(`${base}/jobs`);
  const section = page.getByRole('region', { name: 'Needs attention' });
  await section.waitFor({ timeout: 10000 });
  const message = section.getByText(/^Unexpected error/);
  check((await message.count()) === 1, 'the error shows once');
  const text = await message.first().boundingBox();
  const inner = await message.first().evaluate((node) => node.scrollWidth <= node.clientWidth);
  const retry = await section.getByRole('button', { name: 'Retry', exact: true }).boundingBox();
  check(inner && text.x + text.width <= retry.x, 'a long error stays clear of the buttons');
  check((await section.getByRole('button', { name: 'Show more' }).count()) === 1, 'a long error is collapsed');
});

await scenario('jobs page needs attention queue (desktop)', { width: 1280, height: 720 }, async (page) => {
  let queue = [
    {
      job_id: 'fail-1',
      post_guid: 'guid-fail-1',
      post_id: 101,
      post_title: 'Broken Episode One',
      feed_id: 1,
      feed_title: 'Mock Feed',
      status: 'failed',
      step: 2,
      step_name: 'Transcribing',
      total_steps: 4,
      progress_percentage: 50,
      created_at: '2026-10-01T10:00:00',
      started_at: '2026-10-01T10:00:05',
      completed_at: '2026-10-01T10:05:00',
      failed_at: '2026-10-01T10:05:00',
      error_message: 'Long Whisper failure detail. '.repeat(12),
      attempt_count: 2,
    },
    {
      job_id: 'fail-2',
      post_guid: 'guid-fail-2',
      post_id: 102,
      post_title: 'Broken Episode Two',
      feed_id: 1,
      feed_title: 'Mock Feed',
      status: 'failed',
      step: 3,
      step_name: 'Classifying ads',
      total_steps: 4,
      progress_percentage: 75,
      created_at: '2026-10-01T09:00:00',
      started_at: '2026-10-01T09:00:05',
      completed_at: '2026-10-01T09:02:00',
      failed_at: '2026-10-01T09:02:00',
      error_message: 'Rate limit exceeded',
      attempt_count: 1,
    },
  ];
  let dismissedId = null;
  let retriedId = null;

  await page.route('**/api/jobs/failed?*', (r) =>
    r.fulfill({ json: { items: queue, total: queue.length, limit: 50, offset: 0 } })
  );
  await page.route('**/api/jobs/failed/count', (r) =>
    r.fulfill({ json: { count: queue.length } })
  );
  await page.route('**/api/job-manager/status', (r) =>
    r.fulfill({ json: { run: null } })
  );
  await page.route('**/api/jobs/*/dismiss', (r) => {
    const match = r.request().url().match(/\/api\/jobs\/([^/]+)\/dismiss/);
    dismissedId = match ? decodeURIComponent(match[1]) : null;
    queue = queue.filter((item) => item.job_id !== dismissedId);
    return r.fulfill({ json: { status: 'dismissed', job_id: dismissedId, message: 'Failed job dismissed' } });
  });
  await page.route('**/api/jobs/*/retry', (r) => {
    const match = r.request().url().match(/\/api\/jobs\/([^/]+)\/retry/);
    retriedId = match ? decodeURIComponent(match[1]) : null;
    queue = queue.filter((item) => item.job_id !== retriedId);
    return r.fulfill({ json: { status: 'started', job_id: 'retry-job-1', message: 'Started' } });
  });

  await page.goto(`${base}/`);
  const navBadge = page.getByTestId('jobs-nav-failed-badge');
  await navBadge.waitFor({ timeout: 10000 });
  check((await navBadge.textContent())?.trim() === '2', 'Jobs nav badge shows failed queue count 2');

  await page.getByRole('link', { name: /Jobs/ }).first().click();
  const section = page.getByRole('region', { name: 'Needs attention' });
  await section.waitFor({ timeout: 10000 });
  check(await section.getByRole('link', { name: 'Broken Episode One' }).isVisible(), 'Needs attention links to episode feed');

  // Expand and collapse long error message
  await section.getByRole('button', { name: 'Show more' }).click();
  check(await section.getByRole('button', { name: 'Show less' }).isVisible(), 'Long error message toggles open');
  await section.getByRole('button', { name: 'Show less' }).click();

  // Dismiss first row
  await section.getByRole('button', { name: 'Dismiss', exact: true }).first().click();
  await page.waitForFunction(() => !document.body.innerText.includes('Broken Episode One'));
  check(dismissedId === 'fail-1', 'Dismiss calls /api/jobs/fail-1/dismiss');
  check((await navBadge.textContent())?.trim() === '1', 'Nav badge decrements to 1 after dismiss');

  // Retry remaining row
  await section.getByRole('button', { name: 'Retry', exact: true }).first().click();
  await page.waitForFunction(() => !document.body.innerText.includes('Needs attention'));
  check(retriedId === 'fail-2', 'Retry calls /api/jobs/fail-2/retry');
  check((await navBadge.count()) === 0, 'Nav badge disappears when queue is empty');
});

await scenario('jobs page ignores superseded queue responses', { width: 1280, height: 720 }, async (page) => {
  let queue = Array.from({ length: 60 }, (_, i) => ({
    job_id: `fail-${i + 1}`, post_guid: `guid-fail-${i + 1}`, post_id: 101 + i, post_title: `Broken ${i + 1}`,
    feed_id: 1, feed_title: 'Mock Feed', status: 'failed', step: 2, step_name: 'Transcribing', total_steps: 4,
    progress_percentage: 50, created_at: '2026-10-01T10:00:00', started_at: '2026-10-01T10:00:05',
    completed_at: '2026-10-01T10:05:00', failed_at: '2026-10-01T10:05:00', error_message: 'Rate limit exceeded', attempt_count: 1,
  }));
  // Each held response keeps the queue as it was when it was requested.
  const held = [];
  let holding = false;
  await page.route('**/api/jobs/failed?*', async (r) => {
    const params = new URL(r.request().url()).searchParams;
    const offset = Number(params.get('offset'));
    const json = { items: queue.slice(offset, offset + Number(params.get('limit'))), total: queue.length, limit: 50, offset };
    if (holding) await new Promise((resolve) => held.push(resolve));
    return r.fulfill({ json }).catch(() => {});
  });
  await page.route('**/api/jobs/failed/count', (r) => r.fulfill({ json: { count: queue.length } }));
  await page.route('**/api/jobs/*/dismiss', (r) => {
    const id = decodeURIComponent(r.request().url().match(/\/api\/jobs\/([^/]+)\//)[1]);
    queue = queue.filter((item) => item.job_id !== id);
    return r.fulfill({ json: { status: 'dismissed', message: 'Failed job dismissed' } });
  });
  const requests = async (count) => {
    for (let i = 0; i < 50 && held.length < count; i++) await page.waitForTimeout(100);
    await page.waitForTimeout(300);
    return held.length;
  };
  const respond = async (index) => {
    held[index]();
    await page.waitForTimeout(500);
  };

  await page.goto(`${base}/jobs`);
  const section = page.getByRole('region', { name: 'Needs attention' });
  await section.waitFor({ timeout: 10000 });
  const rows = section.getByRole('link', { name: /^Broken \d+$/ });
  const first = section.getByRole('link', { name: 'Broken 1', exact: true });
  const refresh = page.getByRole('button', { name: 'Refresh', exact: true }).first();
  const navBadge = page.getByTestId('jobs-nav-failed-badge');
  check(await rows.count() === 50, 'the queue starts with one page');

  holding = true;
  await refresh.click();
  await requests(1);
  await section.getByRole('button', { name: 'Dismiss', exact: true }).first().click();
  check(await requests(2) === 2, 'a dismiss refreshes the queue without waiting for an older request');
  await respond(1);
  check(await first.count() === 0, 'the dismissed failure leaves the queue');
  await respond(0);
  check(await first.count() === 0, 'an older response does not restore a dismissed failure');
  check((await navBadge.textContent())?.trim() === '59', 'an older response does not restore the old count');

  await refresh.click();
  await requests(3);
  await refresh.click();
  await refresh.click();
  check(await requests(4) === 3, 'refreshes do not overlap');
  await respond(2);
  check(await requests(4) === 4, 'one more refresh runs afterwards');
  await respond(3);
  check(await requests(5) === 4, 'and only one');

  await refresh.click();
  await requests(5);
  await section.getByRole('button', { name: 'Load more' }).click();
  await requests(6);
  await respond(5);
  check(await rows.count() === 59, 'Load more adds the next page');
  await respond(4);
  check(await rows.count() === 59, 'an older refresh does not drop the loaded page');
  await requests(7);
  await respond(6);
  check(await rows.count() === 59 && held.length === 7, 'the replaced refresh runs once Load more is done');
});

await scenario('jobs page needs attention notices (desktop)', { width: 1280, height: 720 }, async (page) => {
  let queue = ['One', 'Two', 'Three'].map((name, i) => ({
    job_id: `fail-${i + 1}`,
    post_guid: `guid-fail-${i + 1}`,
    post_id: 101 + i,
    post_title: `Broken Episode ${name}`,
    feed_id: 1,
    feed_title: 'Mock Feed',
    status: 'failed',
    step: 2,
    step_name: 'Transcribing',
    total_steps: 4,
    progress_percentage: 50,
    created_at: '2026-10-01T10:00:00',
    started_at: '2026-10-01T10:00:05',
    completed_at: '2026-10-01T10:05:00',
    failed_at: '2026-10-01T10:05:00',
    error_message: 'Rate limit exceeded',
    attempt_count: 1,
  }));
  let queueStatus = 200;
  let retryResult = { status: 'started', job_id: 'retry-job-1', message: 'Job queued for processing' };

  page.on('dialog', (dialog) => dialog.accept());
  await page.route('**/api/jobs/failed?*', (r) =>
    r.fulfill({ status: queueStatus, json: { items: queue, total: queue.length, limit: 50, offset: 0 } })
  );
  await page.route('**/api/jobs/failed/count', (r) => r.fulfill({ json: { count: queue.length } }));
  await page.route('**/api/job-manager/status', (r) => r.fulfill({ json: { run: null } }));
  await page.route('**/api/jobs/failed/retry-all', (r) =>
    r.fulfill({
      json: {
        status: 'ok', retried_count: 0, skipped_count: 0, failed_count: 1,
        could_not_start: [{ post_guid: 'guid-fail-1', reason: 'worker unavailable' }],
        could_not_start_count: 1, remaining_count: queue.length, job_ids: [], message: 'Retried 0 failed jobs',
      },
    })
  );
  const removeRow = (r) => {
    const id = decodeURIComponent(r.request().url().match(/\/api\/jobs\/([^/]+)\//)[1]);
    queue = queue.filter((item) => item.job_id !== id);
  };
  await page.route('**/api/jobs/*/dismiss', (r) => {
    removeRow(r);
    return r.fulfill({ json: { status: 'dismissed', message: 'Failed job dismissed' } });
  });
  await page.route('**/api/jobs/*/retry', (r) => {
    removeRow(r);
    return r.fulfill({ json: retryResult });
  });

  await page.goto(`${base}/`);
  await page.getByRole('link', { name: /Jobs/ }).first().click();
  const section = page.getByRole('region', { name: 'Needs attention' });
  await section.waitFor({ timeout: 10000 });
  const bulkNotice = section.getByText("couldn't be started", { exact: false });
  const retryAll = async () => {
    await section.getByRole('button', { name: 'Retry all' }).click();
    await bulkNotice.waitFor({ timeout: 10000 });
    await section.getByRole('button', { name: 'Retry all' }).waitFor({ timeout: 10000 });
  };

  await retryAll();
  await section.getByRole('button', { name: 'Dismiss notice' }).click();
  check((await bulkNotice.count()) === 0, 'Retry all notice can be dismissed');

  await retryAll();
  await section.getByRole('button', { name: 'Dismiss', exact: true }).first().click();
  await section.getByText('Broken Episode One').waitFor({ state: 'detached', timeout: 10000 });
  check((await bulkNotice.count()) === 0, 'Dismissing a row clears the Retry all notice');

  await retryAll();
  await section.getByRole('button', { name: 'Retry', exact: true }).first().click();
  await section.getByText('Broken Episode Two').waitFor({ state: 'detached', timeout: 10000 });
  check((await bulkNotice.count()) === 0, 'Retrying a row clears the Retry all notice');

  // Last row is already processed: the row clears and the reason stays visible.
  retryResult = { status: 'skipped', job_id: 'skip-1', message: 'Post already processed' };
  await section.getByRole('button', { name: 'Retry', exact: true }).first().click();
  await section.getByRole('link', { name: 'Broken Episode Three' }).waitFor({ state: 'detached', timeout: 10000 });
  check(
    await section.getByText('Not retried: Broken Episode Three · Post already processed').isVisible(),
    'Retry that starts nothing says why, even with an empty queue'
  );
  check((await section.getByRole('button', { name: 'Retry all' }).count()) === 0, 'Empty queue has no bulk actions');
  await section.getByRole('button', { name: 'Dismiss notice' }).click();
  check((await section.count()) === 0, 'Section disappears once the notice is dismissed');

  queueStatus = 500;
  await page.getByRole('button', { name: /^Refresh/ }).first().click();
  await section.waitFor({ timeout: 10000 }).catch(() => {});
  check(
    (await section.getByText('Failed to load failed episodes').count()) === 1,
    'Queue load error shows with an empty queue'
  );
});

await scenario('jobs page estimates and queue ETA (desktop)', { width: 1280, height: 800 }, async (page) => {
  const etaRun = new Date(Date.now() + 12 * 60 * 1000).toISOString();
  const etaPending = new Date(Date.now() + 18 * 60 * 1000).toISOString();
  let activeJobs = [
    {
      job_id: 'job-running-eta',
      post_guid: 'guid-running',
      post_title: 'Running Episode',
      feed_title: 'Mock Feed',
      status: 'running',
      priority: 2,
      step: 2,
      step_name: 'Transcribing audio',
      total_steps: 4,
      progress_percentage: 50,
      created_at: '2026-10-01T00:00:00',
      started_at: '2026-10-01T00:00:10',
      completed_at: null,
      error_message: null,
      stage_history: [],
      estimated_total_seconds: 900,
      estimated_remaining_seconds: 720,
      eta_at: etaRun,
      estimate_basis: 'history',
      is_overrun: false,
    },
    {
      job_id: 'job-pending-rough',
      post_guid: 'guid-pending',
      post_title: 'Queued Episode',
      feed_title: 'Mock Feed',
      status: 'pending',
      priority: 1,
      step: 0,
      step_name: 'Queued',
      total_steps: 4,
      progress_percentage: 0,
      created_at: '2026-10-01T00:01:00',
      started_at: null,
      completed_at: null,
      error_message: null,
      stage_history: [],
      estimated_total_seconds: 360,
      estimated_remaining_seconds: 360,
      eta_at: etaPending,
      estimate_basis: 'fallback',
      is_overrun: false,
    },
  ];

  await page.route('**/api/jobs/active*', (r) => r.fulfill({ json: activeJobs }));
  await page.route('**/api/job-manager/status', (r) =>
    r.fulfill({
      json: {
        run: {
          id: 'run-1',
          status: 'running',
          trigger: 'interactive_start',
          started_at: '2026-10-01T00:00:00',
          completed_at: null,
          updated_at: '2026-10-01T00:01:00',
          total_jobs: 2,
          queued_jobs: 1,
          running_jobs: 1,
          completed_jobs: 0,
          failed_jobs: 0,
          skipped_jobs: 0,
          counters_reset_at: null,
          progress_percentage: 0,
        },
      },
    })
  );

  await page.goto(`${base}/`);
  await page.getByRole('link', { name: 'Jobs' }).first().click();
  await page.getByText('Running Episode', { exact: true }).waitFor({ timeout: 15000 });
  await settle(page);

  const queueBanner = page.getByTestId('queue-eta-summary');
  check(await queueBanner.isVisible(), 'jobs page shows cumulative queue ETA banner');
  check((await queueBanner.textContent())?.includes('~18 min') ?? false, 'queue ETA banner shows cumulative total');
  activeJobs = [...activeJobs, { ...activeJobs[0], feed_title: 'Second Feed' }];
  await page.waitForTimeout(1200);
  check((await queueBanner.textContent())?.includes('~18 min') ?? false, 'duplicate shared-guid job does not double queue total');
  check((await page.getByText('~12 min left').count()) > 0, 'running job card shows remaining time estimate');
  check((await page.getByText('~6 min').count()) > 0, 'pending job card shows total time estimate');
  check((await page.getByText('rough', { exact: true }).count()) >= 1, 'fallback estimate is marked as rough');

  // Verify overrun running stage displays "Taking longer than usual" instead of "~5s left".
  activeJobs = [
    {
      ...activeJobs[0],
      estimated_remaining_seconds: 5,
      is_overrun: true,
    },
  ];
  await page.getByRole('button', { name: 'Refresh' }).click();
  await page.getByText('Taking longer than usual').first().waitFor({ timeout: 5000 });
  check((await page.getByText('~5s left').count()) === 0, 'overrun running job hides misleading ~5s left');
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

await scenario('download original button visibility and disabled state', { width: 1280, height: 800 }, async (page) => {
  const twoEpisodes = [
    {
      ...episodes[0],
      id: 101,
      guid: 'guid-with-original',
      title: 'Episode With Original',
      has_processed_audio: true,
      has_unprocessed_audio: true,
    },
    {
      ...episodes[1],
      id: 102,
      guid: 'guid-without-original',
      title: 'Episode Without Original',
      has_processed_audio: true,
      has_unprocessed_audio: false,
    },
  ];
  await page.route('**/api/feeds/*/posts*', (r) =>
    r.fulfill({
      json: { items: twoEpisodes, total: 2, page: 1, page_size: 25, total_pages: 1, whitelisted_total: 2 },
    })
  );
  // Setting = 0: button must not appear at all.
  await page.goto(`${base}/`);
  await page.getByRole('button', { name: /^Mock Feed/ }).first().click().catch(() => page.getByText('Mock Feed', { exact: true }).first().click());
  await page.getByText('Episode With Original', { exact: true }).waitFor({ timeout: 15000 });
  await settle(page);
  check(
    (await page.getByRole('button', { name: 'Download original' }).count()) === 0,
    'original_audio_retention_days=0 hides Download original button'
  );

  // Setting = 7: enabled when has_unprocessed_audio=true, disabled with tooltip when false.
  const retentionConfig = structuredClone(config);
  retentionConfig.config.app.original_audio_retention_days = 7;
  await page.route('**/api/config', (r) => r.fulfill({ json: retentionConfig }));
  await page.goto(`${base}/`);
  await page.getByRole('button', { name: /^Mock Feed/ }).first().click().catch(() => page.getByText('Mock Feed', { exact: true }).first().click());
  await page.getByText('Episode With Original', { exact: true }).waitFor({ timeout: 15000 });
  await settle(page);
  const origButtons = page.getByRole('button', { name: 'Download original' });
  check((await origButtons.count()) === 2, 'original_audio_retention_days=7 shows Download original button');
  if ((await origButtons.count()) === 2) {
    check(await origButtons.nth(0).isEnabled(), 'Download original enabled when has_unprocessed_audio is true');
    check(await origButtons.nth(1).isDisabled(), 'Download original disabled when has_unprocessed_audio is false');
    check(
      (await origButtons.nth(1).getAttribute('title')) === 'Original not kept',
      'disabled Download original button shows Original not kept tooltip'
    );
  }
});

await browser.close();

if (failures.length) {
  console.error(`\n${failures.length} check(s) failed`);
  process.exit(1);
}
