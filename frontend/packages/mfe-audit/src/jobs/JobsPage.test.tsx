import { fireEvent, render, screen, waitFor, within } from '@testing-library/react';
import userEvent from '@testing-library/user-event';
import { MemoryRouter } from 'react-router';
import { describe, expect, it, vi } from 'vitest';

import { jobKey, type Job, type JobsApi, type Run, type Runs, type RunsFilter, type Service } from './api';
import { JobsPage } from './JobsPage';

const NOW = new Date('2026-12-03T09:30:00Z'); // 12:30 по Москве
const now = () => NOW;
const ago = (minutes: number) => new Date(NOW.getTime() - minutes * 60_000).toISOString();
const DAY_AGO = '2026-12-02T09:30:00.000Z';

type Last = NonNullable<Job['last']>;

function last(fields: Partial<Last>): Last {
  return {
    id: 1,
    job: 'x',
    started_at: ago(5),
    finished_at: ago(4.5),
    status: 'ok',
    done: 0,
    failed: 0,
    note: null,
    error: null,
    ...fields,
  };
}

function job(service: Service, id: string, title: string, fields: Partial<Job> = {}): Job {
  return {
    service,
    id,
    key: jobKey(service, id),
    title,
    schedule: 'каждые 15 мин',
    measure: 'новые бары',
    checked_at: ago(0.2),
    silent: false,
    last: null,
    last_ok_at: null,
    day: { ok: 0, partial: 0, failed: 0 },
    ...fields,
  };
}

const JOBS: readonly Job[] = [
  job('marketdata', 'iss_candles', 'Бары ISS', {
    last: last({ status: 'partial', done: 96, failed: 2 }),
    last_ok_at: ago(15),
    day: { ok: 40, partial: 3, failed: 0 },
  }),
  job('marketdata', 'cbr_ruonia', 'RUONIA', {
    measure: 'значения ставки',
    last: last({ status: 'failed', failed: 1, started_at: ago(180) }),
    day: { ok: 0, partial: 0, failed: 1 },
  }),
  job('marketdata', 'instruments', 'Список бумаг', { checked_at: null, silent: true }),
  job('refdata', 'iss_sync', 'Сверка справочника', { checked_at: ago(1) }),
  job('booking', 'recalc', 'Пересчёт фондов', {
    measure: 'фонды',
    last: last({ status: 'running', finished_at: null, started_at: ago(2) }),
    last_ok_at: ago(3),
    day: { ok: 21, partial: 0, failed: 0 },
  }),
];

function run(service: Service, jobId: string, id: number, fields: Partial<Run> = {}): Run {
  return { ...last({ id, job: jobId, ...fields }), service, key: `${service}/${id}` };
}

const RUNS: Runs = {
  items: [
    run('marketdata', 'iss_candles', 7, {
      status: 'partial',
      done: 96,
      failed: 2,
      note: 'бумаг: 3',
      error: 'LQDT, 60-мин бары: 404\nLQDT, 15-мин бары: 404',
    }),
    run('booking', 'recalc', 3, { status: 'running', started_at: ago(2), finished_at: null }),
    run('refdata', 'gone', 1, { started_at: ago(26 * 60), finished_at: ago(26 * 60 - 1), done: 5 }),
  ],
  counts: { partial: 1, running: 1, ok: 1 },
  more: false,
};

function fakeApi({
  jobs = JOBS,
  unavailable = [],
  runs = RUNS,
}: { jobs?: readonly Job[] | Error; unavailable?: readonly Service[]; runs?: Runs | Error } = {}) {
  return {
    jobs: vi.fn(() => (jobs instanceof Error ? Promise.reject(jobs) : Promise.resolve({ data: jobs, unavailable }))),
    runs: vi.fn((_filter: RunsFilter) =>
      runs instanceof Error ? Promise.reject(runs) : Promise.resolve({ data: runs, unavailable: [] }),
    ),
  } satisfies JobsApi;
}

function renderPage(api: JobsApi, path = '/jobs', refreshSeconds = 3600) {
  return render(
    <MemoryRouter initialEntries={[path]}>
      <JobsPage api={api} now={now} refreshSeconds={refreshSeconds} />
    </MemoryRouter>,
  );
}

function lastFilter(api: ReturnType<typeof fakeApi>): RunsFilter {
  return api.runs.mock.calls.at(-1)![0];
}

describe('JobsPage', () => {
  it('shows every job with its state, and a summary', async () => {
    renderPage(fakeApi());

    const candles = await screen.findByRole('button', { name: 'Бары ISS — Частично' });
    expect(within(candles).getByText('Цены')).toBeInTheDocument();
    expect(within(candles).getByText('12:25:00 · 5 мин назад')).toBeInTheDocument();
    expect(within(candles).getByText('новые бары: 96 · ошибок: 2')).toBeInTheDocument();
    expect(within(candles).getByText('успешный запуск — 15 мин назад')).toBeInTheDocument();
    expect(within(candles).getByText('за сутки: 43 запуска, с ошибками 3')).toBeInTheDocument();
    expect(within(candles).getByText('проверка только что')).toBeInTheDocument();
    const ruonia = screen.getByRole('button', { name: 'RUONIA — Ошибка' });
    expect(within(ruonia).getByText('успешных запусков не было')).toBeInTheDocument();
    expect(within(ruonia).getByText('за сутки: 1 запуск, с ошибками 1')).toBeInTheDocument();
    const silent = screen.getByRole('button', { name: 'Список бумаг — Не отвечает' });
    expect(within(silent).getByText('проверок не было')).toBeInTheDocument();
    expect(within(silent).getByText('за сутки: 0 запусков')).toBeInTheDocument();
    expect(screen.getByRole('button', { name: 'Сверка справочника — Ждёт работы' })).toHaveTextContent(
      'проверка 1 мин назад',
    );
    expect(screen.getByRole('button', { name: 'Пересчёт фондов — Идёт' })).toBeInTheDocument();

    const tile = (label: string) => screen.getByText(label).nextElementSibling;
    expect(tile('Задачи')).toHaveTextContent('5');
    expect(tile('Не отвечают')).toHaveTextContent('1');
    expect(tile('Последний запуск с ошибкой')).toHaveTextContent('2');
    expect(tile('Запусков за сутки')).toHaveTextContent('65 · с ошибками 4');
    expect(await screen.findByText('обновлено в 12:30:00')).toBeInTheDocument();
    expect(screen.queryByRole('alert')).not.toBeInTheDocument();
  });

  it('warns about services that did not answer', async () => {
    const { unmount } = renderPage(fakeApi({ jobs: JOBS.slice(0, 3), unavailable: ['refdata'] }));

    expect(await screen.findByRole('alert')).toHaveTextContent(
      'Не ответил сервис «Справочник»: его задач здесь нет. Обновите страницу позже.',
    );
    expect(screen.getByRole('group', { name: 'Цены' })).toBeInTheDocument();
    expect(screen.queryByRole('group', { name: 'Справочник' })).not.toBeInTheDocument();
    unmount();

    renderPage(fakeApi({ jobs: JOBS.slice(0, 3), unavailable: ['refdata', 'booking'] }));
    expect(await screen.findByRole('alert')).toHaveTextContent(
      'Не ответили сервисы «Справочник», «Книга»: их задач здесь нет.',
    );
  });

  it('shows runs of a job chosen on its card or in the list', async () => {
    const api = fakeApi();
    renderPage(api);
    expect(lastFilter(api)).toEqual({ job: null, status: null, since: DAY_AGO, till: null });

    const card = await screen.findByRole('button', { name: 'Бары ISS — Частично' });
    await userEvent.click(card);
    expect(lastFilter(api).job).toBe('marketdata/iss_candles');
    expect(card).toHaveAttribute('aria-pressed', 'true');
    expect(screen.getByRole('combobox', { name: 'Задача' })).toHaveValue('marketdata/iss_candles');

    await userEvent.click(card);
    expect(lastFilter(api).job).toBeNull();

    await userEvent.selectOptions(screen.getByRole('combobox', { name: 'Задача' }), 'Пересчёт фондов');
    expect(lastFilter(api).job).toBe('booking/recalc');
    await userEvent.selectOptions(screen.getByRole('combobox', { name: 'Задача' }), 'Все задачи');
    expect(lastFilter(api).job).toBeNull();
  });

  it('filters runs by result, with counts for the period', async () => {
    const api = fakeApi();
    renderPage(api);
    const results = screen.getByRole('group', { name: 'Итог' });

    await userEvent.click(await within(results).findByRole('button', { name: 'Частично 1' }));
    expect(lastFilter(api).status).toBe('partial');
    await userEvent.click(within(results).getByRole('button', { name: 'Ошибка 0' }));
    expect(lastFilter(api).status).toBe('failed');
    await userEvent.click(within(results).getByRole('button', { name: 'Все 3' }));
    expect(lastFilter(api).status).toBeNull();
  });

  it('filters runs by period: last hours or whole days', async () => {
    const api = fakeApi();
    renderPage(api);
    const periods = screen.getByRole('group', { name: 'Период' });

    await userEvent.click(within(periods).getByRole('button', { name: 'Час' }));
    expect(lastFilter(api)).toMatchObject({ since: '2026-12-03T08:30:00.000Z', till: null });
    await userEvent.click(within(periods).getByRole('button', { name: 'Неделя' }));
    expect(lastFilter(api).since).toBe('2026-11-26T09:30:00.000Z');

    await userEvent.click(within(periods).getByRole('button', { name: 'Даты' }));
    expect(lastFilter(api)).toMatchObject({ since: '2026-12-03T00:00:00+03:00', till: '2026-12-04T00:00:00+03:00' });
    fireEvent.change(screen.getByLabelText('С даты'), { target: { value: '2026-12-01' } });
    expect(lastFilter(api).since).toBe('2026-12-01T00:00:00+03:00');
    fireEvent.change(screen.getByLabelText('По дату'), { target: { value: '2026-12-02' } });
    expect(lastFilter(api).till).toBe('2026-12-03T00:00:00+03:00');
    const calls = api.runs.mock.calls.length;
    fireEvent.change(screen.getByLabelText('С даты'), { target: { value: '' } });
    fireEvent.change(screen.getByLabelText('По дату'), { target: { value: '' } });
    expect(api.runs.mock.calls).toHaveLength(calls);

    await userEvent.click(within(periods).getByRole('button', { name: 'Сутки' }));
    expect(lastFilter(api)).toMatchObject({ since: DAY_AGO, till: null });
    expect(screen.queryByLabelText('С даты')).not.toBeInTheDocument();
  });

  it('takes filters from the address and ignores unknown values', async () => {
    const api = fakeApi();
    const { unmount } = renderPage(api, '/jobs?job=booking/recalc&status=failed&period=week');
    expect(lastFilter(api)).toEqual({
      job: 'booking/recalc',
      status: 'failed',
      since: '2026-11-26T09:30:00.000Z',
      till: null,
    });
    unmount();

    renderPage(api, '/jobs?status=lost&period=year');
    expect(lastFilter(api)).toMatchObject({ status: null, since: DAY_AGO });
    await screen.findByText('бумаг: 3');
  });

  it('opens a run with what it did and its errors', async () => {
    renderPage(fakeApi());

    const row = (await screen.findByText('бумаг: 3')).closest('tr')!;
    expect(within(row).getByText('LQDT, 60-мин бары: 404')).toBeInTheDocument();
    expect(within(row).getByText('30 сек')).toBeInTheDocument();
    await userEvent.click(row);
    const panel = screen.getByRole('dialog', { name: 'Запуск задачи' });
    expect(within(panel).getByText('Частично')).toBeInTheDocument();
    expect(within(panel).getByText(/Часть работы сделана/)).toBeInTheDocument();
    expect(within(panel).getByText('Итог словами')).toBeInTheDocument();
    expect(within(panel).getAllByRole('listitem').map((li) => li.textContent)).toEqual([
      'LQDT, 60-мин бары: 404',
      'LQDT, 15-мин бары: 404',
    ]);
    await userEvent.click(within(panel).getByRole('button', { name: 'Закрыть' }));
    expect(screen.queryByRole('dialog')).not.toBeInTheDocument();

    const running = screen.getByText('Пересчёт фондов', { selector: 'td' }).closest('tr')!;
    fireEvent.keyDown(running, { key: ' ' });
    expect(screen.queryByRole('dialog')).not.toBeInTheDocument();
    fireEvent.keyDown(running, { key: 'Enter' });
    const open = screen.getByRole('dialog', { name: 'Запуск задачи' });
    expect(within(open).getByText('Конец').nextElementSibling).toHaveTextContent('—');
    expect(within(open).getByText('2 мин 00 сек')).toBeInTheDocument();
    expect(within(open).queryByText('Ошибки')).not.toBeInTheDocument();
    await userEvent.click(within(open).getByRole('button', { name: 'Закрыть' }));

    // Задачи, которой нет в списке (сервис её больше не объявляет), — по id.
    const unknown = screen.getByText('gone').closest('tr')!;
    expect(within(unknown).getByText('02.12 10:30:00')).toBeInTheDocument();
    expect(within(unknown).getByText('сделано: 5')).toBeInTheDocument();
    await userEvent.click(unknown);
    const gone = screen.getByRole('dialog', { name: 'Запуск задачи' });
    expect(within(gone).getByText('02.12 10:31:00')).toBeInTheDocument();
    expect(within(gone).queryByText('Итог словами')).not.toBeInTheDocument();
  });

  it('says when there are no runs or more than shown', async () => {
    const { unmount } = renderPage(fakeApi({ runs: { items: [], counts: {}, more: false } }));
    expect(await screen.findByText('Запусков с такими условиями нет.')).toBeInTheDocument();
    unmount();

    renderPage(fakeApi({ runs: { ...RUNS, more: true } }));
    expect(
      await screen.findByText('Показаны последние 300 запусков — сузьте период или выберите задачу.'),
    ).toBeInTheDocument();
  });

  it('shows why the journal is not available', async () => {
    renderPage(fakeApi({ jobs: new Error('offline'), runs: new Error('offline') }));

    await waitFor(() => expect(screen.getAllByRole('alert')).toHaveLength(2));
    expect(screen.getAllByRole('alert')[0]).toHaveTextContent('Не удалось связаться с сервером');
    expect(screen.queryByText('обновлено в', { exact: false })).not.toBeInTheDocument();
    expect(screen.getByRole('combobox', { name: 'Задача' }).querySelectorAll('option')).toHaveLength(1);
  });

  it('refreshes on its own every few seconds and on request', async () => {
    const api = fakeApi();
    renderPage(api, '/jobs', 0.02);

    await waitFor(() => expect(api.jobs.mock.calls.length).toBeGreaterThanOrEqual(3));
    const toggle = screen.getByRole('button', { name: 'Автообновление' });
    expect(toggle).toHaveAttribute('aria-pressed', 'true');
    await userEvent.click(toggle);
    expect(toggle).toHaveAttribute('aria-pressed', 'false');
    const [jobsCalls, runsCalls] = [api.jobs.mock.calls.length, api.runs.mock.calls.length];
    await new Promise((resolve) => setTimeout(resolve, 100));
    expect(api.jobs.mock.calls).toHaveLength(jobsCalls);

    await userEvent.click(screen.getByRole('button', { name: 'Обновить' }));
    await waitFor(() => expect(api.jobs.mock.calls).toHaveLength(jobsCalls + 1));
    expect(api.runs.mock.calls).toHaveLength(runsCalls + 1);
  });
});
