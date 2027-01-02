import { expect, test, type Page } from '@playwright/test';
import {
  API,
  VIRTUAL_TIME,
  cancelAll,
  contrastViolations,
  killBackend,
  sessionsOf,
  startBackend,
} from './support/live';
import {
  at,
  command,
  openLab,
  scenarioOf,
  sentBy,
  sessionsOfCode,
  sql,
  stored,
} from './support/lab';
import { neutralCode, newSession } from './support/vehicle';

/** The lab: what will happen is chosen here, and nothing is made before the person says so. */
test.afterEach(() => cancelAll());

const button = (page: Page, name: string) => page.getByRole('button', { name, exact: true });
const state = (page: Page) => page.locator('[data-runner]');
const is = (page: Page, name: string, timeout = VIRTUAL_TIME) =>
  expect(state(page)).toHaveAttribute('data-runner', name, { timeout });
const idOf = (page: Page) => new URL(page.url()).searchParams.get('session')!;
async function make(page: Page): Promise<string> {
  await button(page, 'Make the session').click();
  await page.waitForURL(/lab\.html\?session=/);
  await is(page, 'CREATED');
  return idOf(page);
}

test('looking at every preset and Reset send only GET and change no stored row', async ({
  browser,
}) => {
  const running = await newSession('healthy', 1);
  const ended = await newSession('actual_stall', 'instant');
  await expect
    .poll(async () => (await sessionsOf([ended]))[0].runner_state, { timeout: VIRTUAL_TIME })
    .toBe('FINISHED');
  await command(running, 'pause');
  const before = stored();
  const lab = await openLab(browser);
  const { page } = lab;
  const seen: string[] = [];
  for (const name of [
    'Healthy',
    'A Actual transfer stall',
    'B Stale progress display',
    'C Missing telemetry',
  ]) {
    await page.getByRole('radio', { name }).check();
    seen.push(await page.locator('.preview-steps').innerText());
  }
  await page.getByRole('checkbox', { name: /with recovery/ }).check();
  seen.push(await page.locator('.preview-steps').innerText());
  expect(new Set(seen).size).toBe(5);
  expect(seen[1]).toMatch(/t = 400 s to 700 s\s+Injected fault: No byte arrives/);
  await page.getByLabel('Target version').fill('SYN-9');
  await page.getByLabel('Seed').fill('7');
  await page.getByLabel('Speed').selectOption('instant');
  await page.getByLabel('Vehicle', { exact: true }).selectOption({ index: 1 });
  await button(page, 'Reset the inputs').click();
  await expect(page.getByRole('radio', { name: 'Healthy' })).toBeChecked();
  await expect(page.getByLabel('Target version')).toHaveValue('SYN-1.5.0');
  await expect(page.getByLabel('Seed')).toHaveValue('42');
  await expect(page.getByLabel('Speed')).toHaveValue('60');
  await expect(page.getByLabel('Vehicle', { exact: true })).toHaveValue('new');
  expect(sentBy(lab)).toEqual([]);
  expect(lab.refused()).toEqual([]);
  expect(stored()).toEqual(before);
  await lab.close();
});

for (const [name, slug, recovery] of [
  ['Healthy', 'healthy', false],
  ['A Actual transfer stall', 'actual_stall', false],
  ['B Stale progress display', 'stale_display', false],
  ['C Missing telemetry', 'missing_telemetry', false],
  ['C Missing telemetry', 'missing_telemetry_recovery', true],
] as const)
  test(`${slug}: made once as chosen, and the simulation does what the preview said`, async ({
    browser,
  }) => {
    const lab = await openLab(browser);
    const { page } = lab;
    await page.getByRole('radio', { name }).check();
    if (recovery) await page.getByRole('checkbox', { name: /with recovery/ }).check();
    await page.getByLabel('Seed').fill('7');
    await page.getByLabel('Speed').selectOption('instant');
    const begins = await page
      .locator('.preview-steps li')
      .evaluateAll((all) => all.map((one) => Number((one as HTMLElement).dataset.from)));
    // Two presses are one wish.
    await button(page, 'Make the session').dblclick();
    await page.waitForURL(/\?session=/);
    await is(page, 'CREATED');
    const id = idOf(page);
    expect(scenarioOf(id)).toBe(`${slug} 7`);
    expect(sentBy(lab)).toEqual(['POST vehicles', 'POST sessions']);
    await button(page, 'Start').click();
    await is(page, 'FINISHED');
    const real = sql(
      `SELECT sim_ms - (SELECT sim_ms FROM private.state_transitions WHERE session_id = '${id}' AND to_stage = 'DOWNLOADING') FROM private.state_transitions WHERE session_id = '${id}' ORDER BY event_id`,
    ).map(Number);
    for (const moment of real.filter((one) => one >= 0)) expect(begins).toContain(moment);
    expect(Math.max(...begins)).toBe(Math.max(...real));
    await expect(page.getByRole('link', { name: /^Evaluation/ })).toBeVisible();
    expect(lab.refused()).toEqual([]);
    await lab.close();
  });

test('the page refuses what the API refuses, beside the field, and the API has the last word', async ({
  browser,
}) => {
  const lab = await openLab(browser);
  const { page } = lab;
  const before = stored();
  const scenario = (await (await fetch(`${API}/scenarios`)).json()).items[0].id as string;
  const vehicle = sql(
    "SELECT id FROM observed.vehicles WHERE last_confirmed_version = 'SYN-1.4.0' LIMIT 1",
  )[0];
  /** Asked with a speed that no API takes, so that nothing is ever made by this question. */
  const refusedByApi = async (field: string, body: object): Promise<boolean> => {
    const answer = await fetch(`${API}/sessions`, {
      method: 'POST',
      headers: { 'content-type': 'application/json' },
      body: JSON.stringify({
        vehicle_id: vehicle,
        scenario_id: scenario,
        target_version: 'SYN-1.5.0',
        speed: 7,
        ...body,
      }),
    });
    const { details } = await answer.json();
    return details.errors.some((one: { location: string }) => one.location === `body.${field}`);
  };
  for (const [label, field, values] of [
    ['Seed', 'seed', ['0', '42', '2147483647', '2147483648', '-1', '1.5']],
    [
      'Target version',
      'target_version',
      ['SYN-1.5.0', 'a', 'a b', '.a', 'x'.repeat(64), 'x'.repeat(65), 'é'],
    ],
  ] as const) {
    for (const value of values) {
      const input = page.getByLabel(label);
      await input.fill(value);
      const wrong = (await input.getAttribute('aria-invalid')) === 'true';
      const sent = field === 'seed' ? { seed: Number(value) } : { target_version: value };
      expect([value, wrong]).toEqual([value, await refusedByApi(field, sent)]);
    }
    await button(page, 'Reset the inputs').click();
  }
  // Wrong inputs are not sent, and the keyboard is where the error is.
  await page.getByLabel('Seed').fill('-1');
  await button(page, 'Make the session').click();
  await expect(page.getByLabel('Seed')).toBeFocused();
  await expect(page.locator('#seed-says')).toHaveText('The seed is a whole number without a sign.');
  expect(sentBy(lab)).toEqual([]);
  expect(stored()).toEqual(before);

  // What the page cannot know: the version of a known vehicle has changed meanwhile.
  await button(page, 'Reset the inputs').click();
  const code = neutralCode();
  await fetch(`${API}/vehicles`, {
    method: 'POST',
    headers: { 'content-type': 'application/json' },
    body: JSON.stringify({
      synthetic_code: code,
      profile: 'synthetic-sedan-lr-v1',
      last_confirmed_version: 'SYN-1.4.0',
    }),
  });
  await page.reload();
  await page.getByLabel('Vehicle', { exact: true }).selectOption({ label: `${code} (SYN-1.4.0)` });
  sql(
    `UPDATE observed.vehicles SET last_confirmed_version = 'SYN-1.5.0' WHERE synthetic_code = '${code}'`,
  );
  await button(page, 'Make the session').click();
  await expect(page.locator('#target-says')).toHaveText(
    'The target version is the version that the vehicle has already.',
  );
  expect(sessionsOfCode(code)).toEqual([]);
  // The same vehicle with another target is accepted.
  await page.getByLabel('Target version').fill('SYN-1.6.0');
  await make(page);
  expect(sessionsOfCode(code)).toHaveLength(1);
  await lab.close();
});

test('control: every command, its reason when it is not possible, and the real state after a reload', async ({
  browser,
}) => {
  const id = await newSession('healthy', 1, undefined, neutralCode());
  await command(id, 'pause');
  const lab = await openLab(browser, `?session=${id}`);
  const { page } = lab;
  await is(page, 'OPERATOR_PAUSED');
  const why = (name: string) => page.locator(`#${name}-why`);
  await expect(button(page, 'Start')).toBeDisabled();
  await expect(why('start')).toHaveText('It has begun; Resume goes on.');
  await expect(button(page, 'Pause')).toBeDisabled();
  await expect(why('pause')).toHaveText('It is paused.');
  await page.reload();
  await is(page, 'OPERATOR_PAUSED');
  expect(sentBy(lab)).toEqual([]);

  await button(page, 'Resume').click();
  await is(page, 'RUNNING');
  await expect(why('resume')).toHaveText('It is running.');
  const then = Number(await page.locator('[data-sim]').getAttribute('data-sim'));
  await expect
    .poll(async () => Number(await page.locator('[data-sim]').getAttribute('data-sim')))
    .toBeGreaterThan(then);
  await page.getByLabel('Speed', { exact: true }).selectOption('5');
  await expect(page.locator('.lab-state')).toContainText('5x');
  await expect(page.locator('.lab-state')).toContainText('known after ten seconds on the clock');
  await expect(page.locator('.lab-state')).toContainText('over the last ten seconds', {
    timeout: 30_000,
  });
  // Another window pauses it: this one shows it, and its own old command is refused in words.
  await command(id, 'pause');
  await is(page, 'OPERATOR_PAUSED');
  await expect(page.getByText('The evaluation opens when the session has ended.')).toBeVisible();
  await button(page, 'Cancel for good').click();
  await is(page, 'CANCELLED');
  for (const name of ['start', 'pause', 'resume', 'cancel', 'speed'])
    await expect(why(name)).toHaveText('It was cancelled.');
  await expect(page.getByRole('link', { name: /^Evaluation/ })).toHaveAttribute(
    'href',
    `evaluation.html?session=${id}`,
  );
  expect(sentBy(lab)).toEqual(['POST resume', 'PATCH speed', 'POST cancel']);
  expect(lab.refused()).toEqual([]);
  await lab.close();
});

test('a command whose answer is lost is not called done, and the state is read again', async ({
  browser,
}) => {
  const id = await newSession('healthy', 1, undefined, neutralCode());
  const lab = await openLab(browser, `?session=${id}`);
  const { page } = lab;
  await is(page, 'RUNNING');
  lab.lose('POST pause', 'after');
  await button(page, 'Pause').click();
  await expect(page.getByRole('alert')).toContainText('it is not known whether');
  await is(page, 'OPERATOR_PAUSED');
  // The state changed behind the page: the server refuses, and its words are shown.
  await page.route('**/resume', async (route) => {
    await command(id, 'cancel');
    await route.continue();
  });
  await button(page, 'Resume').click();
  await expect(page.getByRole('alert')).toContainText('The session is CANCELLED.');
  await is(page, 'CANCELLED');
  await lab.close();
});

for (const order of ['before the command', 'while the command is under way'])
  test(`a read sent ${order} is answered after it: the older state does not come back`, async ({
    browser,
  }) => {
    const id = await newSession('healthy', 1, undefined, neutralCode());
    const page = await browser.newPage();
    await page.goto(at(`/lab.html?session=${id}`));
    await is(page, 'RUNNING');
    // Every state that the page shows from now on, also one that stays for a moment only.
    await page.evaluate(() => {
      const seen: string[] = [];
      const panel = document.querySelector<HTMLElement>('[data-runner]')!;
      new MutationObserver(() => seen.push(panel.dataset.runner!)).observe(panel, {
        attributeFilter: ['data-runner'],
      });
      Object.assign(window, { seen });
    });
    const gate = () => {
      let open = (): void => undefined;
      const opened = new Promise<void>((done) => (open = done));
      return { open, opened };
    };
    const [readDone, sendRead, sendCommand, sendRest] = [gate(), gate(), gate(), gate()];
    const isRead = (url: URL) => url.pathname === `/api/v1/sessions/${id}`;
    /** The next read is the old one.  Those after it wait as well, so that none covers it up. */
    let held = 0;
    let answered = false;
    const holdReads = () =>
      page.route(isRead, async (route) => {
        held += 1;
        if (held > 1) {
          await sendRest.opened;
          await route.continue();
          return;
        }
        const response = await route.fetch();
        expect((await response.json()).runner_state).toBe('RUNNING');
        readDone.open();
        await sendRead.opened;
        await route.fulfill({ response });
        answered = true;
      });
    if (order === 'before the command') {
      await holdReads();
      await readDone.opened;
      await button(page, 'Cancel for good').click();
    } else {
      await page.route('**/cancel', async (route) => {
        await sendCommand.opened;
        await route.continue();
      });
      await button(page, 'Cancel for good').click();
      await expect(page.locator('#cancel-why')).toHaveText('Waiting for the answer…');
      await holdReads();
      await readDone.opened;
      sendCommand.open();
    }
    await is(page, 'CANCELLED');
    sendRead.open();
    await expect.poll(() => answered).toBe(true);
    // The page has the old answer now and nothing newer.
    await page.waitForTimeout(500);
    const seen = () => page.evaluate(() => (window as unknown as { seen: string[] }).seen);
    expect(await seen()).toEqual(['CANCELLED']);
    sendRest.open();
    await page.waitForTimeout(500);
    expect(await seen()).toEqual(['CANCELLED']);
    await page.close();
  });

test('the backend goes and comes back: the old state says so, nothing goes on by itself', async ({
  browser,
}) => {
  const id = await newSession('healthy', 1, undefined, neutralCode());
  const lab = await openLab(browser, `?session=${id}`);
  const { page } = lab;
  await is(page, 'RUNNING');
  const form = await lab.context.newPage();
  await killBackend();
  await form.goto(page.url().replace(/\?.*/, ''));
  await expect(form.getByRole('heading', { name: 'No connection to the backend' })).toBeVisible();
  await page.bringToFront();
  await expect(page.getByRole('alert')).toContainText('The backend does not answer.');
  await expect(button(page, 'Pause')).toBeDisabled();
  await expect(page.locator('#pause-why')).toHaveText('The backend does not answer.');
  await startBackend();
  await is(page, 'RESTART_PAUSED');
  await expect(page.getByText('Nothing goes on by itself: press Resume.')).toBeVisible();
  await expect(page.getByRole('alert')).toHaveCount(0);
  await form.bringToFront();
  await button(form, 'Try again').click();
  await expect(button(form, 'Make the session')).toBeVisible();
  await page.bringToFront();
  await button(page, 'Resume').click();
  await is(page, 'RUNNING');
  await lab.close();
});

test('the answer to the new session is lost: looked for, found, and made only once', async ({
  browser,
}) => {
  const lab = await openLab(browser);
  const { page } = lab;
  const count = () => sql('SELECT count(*) FROM runner.update_sessions')[0];
  const before = Number(count());
  lab.lose('POST sessions', 'after');
  await make(page);
  expect(Number(count())).toBe(before + 1);
  // Back to the form: the next press is another wish.
  await page.goBack();
  await make(page);
  expect(Number(count())).toBe(before + 2);
  await lab.close();
});

test('the limits in words: ten running, and the stored ones, with what can be done', async ({
  browser,
}) => {
  const ids: string[] = [];
  for (let index = 0; index < 10; index += 1) ids.push(await newSession('healthy', 1));
  const lab = await openLab(browser);
  const { page } = lab;
  const id = await make(page);
  await button(page, 'Start').click();
  await expect(page.getByRole('alert')).toContainText('10 sessions are running');
  await expect(page.locator('.running-list a')).toHaveCount(10);
  await is(page, 'CREATED');
  await command(ids[0], 'cancel');
  await button(page, 'Start').click();
  await is(page, 'RUNNING');
  expect(id).toBe(idOf(page));
  await cancelAll();

  const stands = sql('SELECT count(*) FROM runner.update_sessions')[0];
  await killBackend();
  await startBackend({ OTA_MAX_SESSIONS: stands });
  await page.goto(page.url().replace(/\?.*/, ''));
  await button(page, 'Make the session').click();
  await expect(page.getByRole('alert')).toContainText(`${stands} sessions are stored`);
  await expect(page.getByRole('alert')).toContainText('OTA_MAX_SESSIONS');
  expect(sql('SELECT count(*) FROM runner.update_sessions')[0]).toBe(stands);
  await killBackend();
  await startBackend();
  // The same button makes it now, with the same vehicle.
  await make(page);
  await lab.close();
});

test('by keyboard alone, readable, and nothing wider than the window', async ({ browser }) => {
  for (const width of [1440, 390]) {
    const lab = await openLab(browser, '', width);
    const { page } = lab;
    const fits = async () => {
      const wide = await page.evaluate(() => document.documentElement.scrollWidth);
      expect(wide).toBeLessThanOrEqual(width);
      expect((await contrastViolations(page)).violations).toEqual([]);
    };
    await expect(button(page, 'Make the session')).toBeVisible();
    await page.getByLabel('Seed').fill('-1');
    await fits();
    await button(page, 'Reset the inputs').click();
    /** Tab until this has the focus, which must be visible. */
    const tabTo = async (name: RegExp) => {
      for (let index = 0; index < 60; index += 1) {
        await page.keyboard.press('Tab');
        const now = await page.evaluate(() => {
          const one = document.activeElement as HTMLInputElement;
          const label = one.labels?.[0]?.textContent ?? one.textContent ?? '';
          const { outlineStyle, outlineWidth } = getComputedStyle(one);
          return { label, outline: outlineStyle !== 'none' && outlineWidth !== '0px' };
        });
        if (!name.test(now.label)) continue;
        expect(now.outline).toBe(true);
        return;
      }
      throw new Error(`Tab never reached ${name}`);
    };
    await page.locator('body').press('Home');
    await tabTo(/^Healthy/);
    await page.keyboard.press('ArrowDown');
    await page.keyboard.press('ArrowDown');
    await page.keyboard.press('ArrowDown');
    await expect(page.getByRole('radio', { name: 'C Missing telemetry' })).toBeChecked();
    await tabTo(/with recovery/);
    await page.keyboard.press('Space');
    await tabTo(/^Seed/);
    await page.keyboard.press('ControlOrMeta+A');
    await page.keyboard.type('9');
    await tabTo(/^Make the session$/);
    await page.keyboard.press('Enter');
    await page.waitForURL(/\?session=/);
    await is(page, 'CREATED');
    expect(scenarioOf(idOf(page))).toBe('missing_telemetry_recovery 9');
    await fits();
    await tabTo(/^Start$/);
    await page.keyboard.press('Enter');
    await is(page, 'RUNNING');
    await tabTo(/^Cancel for good$/);
    await page.keyboard.press('Enter');
    await is(page, 'CANCELLED');
    await fits();
    await lab.close();
  }
});
