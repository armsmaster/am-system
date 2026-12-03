import { ApiError, type ApiClient } from '@am/platform';
import { describe, expect, it, vi } from 'vitest';

import { jobsApi, RUNS_LIMIT } from './api';

function run(id: number, startedAt: string, fields: Record<string, unknown> = {}) {
  return {
    id,
    job: 'iss_candles',
    started_at: startedAt,
    finished_at: startedAt,
    status: 'ok',
    done: 1,
    failed: 0,
    note: null,
    error: null,
    ...fields,
  };
}

function job(id: string) {
  return {
    id,
    title: id,
    schedule: 'каждые 15 мин',
    measure: 'бары',
    checked_at: null,
    silent: false,
    last: null,
    last_ok_at: null,
    day: { ok: 0, partial: 0, failed: 0 },
  };
}

/** Клиент, который отвечает по началу пути; ошибка — сервис не ответил. */
function client(answers: Record<string, unknown>) {
  const get = vi.fn((path: string) => {
    const key = Object.keys(answers).find((prefix) => path.startsWith(prefix));
    const answer = key === undefined ? new ApiError(404, null) : answers[key];
    return answer instanceof Error ? Promise.reject(answer) : Promise.resolve(answer);
  });
  return { api: jobsApi({ get } as unknown as ApiClient), get };
}

describe('jobs', () => {
  it('merges the jobs of all services and names the ones that did not answer', async () => {
    const { api, get } = client({
      '/api/marketdata/jobs': [job('iss_candles'), job('iss_history')],
      '/api/refdata/jobs': new ApiError(502, null),
      '/api/booking/jobs': [job('recalc')],
    });

    const { data, unavailable } = await api.jobs();

    expect(get.mock.calls.map(([path]) => path)).toEqual([
      '/api/marketdata/jobs',
      '/api/refdata/jobs',
      '/api/booking/jobs',
    ]);
    expect(data.map((j) => [j.key, j.service])).toEqual([
      ['marketdata/iss_candles', 'marketdata'],
      ['marketdata/iss_history', 'marketdata'],
      ['booking/recalc', 'booking'],
    ]);
    expect(unavailable).toEqual(['refdata']);
  });

  it('fails with the first error when no service answers', async () => {
    const forbidden = new ApiError(403, null);
    const { api } = client({ '/api/marketdata': forbidden, '/api/refdata': new ApiError(502, null) });

    await expect(api.jobs()).rejects.toBe(forbidden);
  });
});

describe('runs', () => {
  it('merges runs of all services: newest first, counts added up', async () => {
    const { api, get } = client({
      '/api/marketdata/jobs/runs': {
        items: [run(7, '2026-12-03T09:15:00Z'), run(6, '2026-12-03T09:00:00Z')],
        counts: { ok: 2, failed: 1 },
        more: false,
      },
      '/api/refdata/jobs/runs': {
        items: [run(1, '2026-12-03T03:00:00Z', { job: 'iss_sync' })],
        counts: { ok: 1 },
        more: false,
      },
      '/api/booking/jobs/runs': {
        items: [run(7, '2026-12-03T09:10:00Z', { job: 'recalc' })],
        counts: { partial: 1 },
        more: true,
      },
    });

    const { data, unavailable } = await api.runs({
      job: null,
      status: null,
      since: '2026-12-02T09:30:00.000Z',
      till: null,
    });

    expect(get).toHaveBeenCalledWith('/api/marketdata/jobs/runs?since=2026-12-02T09%3A30%3A00.000Z&limit=300');
    expect(data.items.map((r) => r.key)).toEqual(['marketdata/7', 'booking/7', 'marketdata/6', 'refdata/1']);
    expect(data.counts).toEqual({ ok: 3, failed: 1, partial: 1 });
    expect(data.more).toBe(true);
    expect(unavailable).toEqual([]);
  });

  it('asks only the service of the chosen job, with status and period', async () => {
    const { api, get } = client({ '/api/booking/jobs/runs': { items: [], counts: {}, more: false } });

    const { data } = await api.runs({
      job: 'booking/recalc',
      status: 'failed',
      since: '2026-12-01T00:00:00+03:00',
      till: '2026-12-04T00:00:00+03:00',
    });

    expect(get.mock.calls).toEqual([
      [
        '/api/booking/jobs/runs?since=2026-12-01T00%3A00%3A00%2B03%3A00&limit=300&job=recalc&status=failed&till=2026-12-04T00%3A00%3A00%2B03%3A00',
      ],
    ]);
    expect(data).toEqual({ items: [], counts: {}, more: false });
  });

  it('shows at most the limit of runs across services', async () => {
    const many = (service: string) => ({
      items: Array.from({ length: 200 }, (_, n) => run(n, new Date(Date.UTC(2026, 11, 3, 0, n)).toISOString())),
      counts: { ok: 200 },
      more: false,
      service,
    });
    const { api } = client({
      '/api/marketdata/jobs/runs': many('marketdata'),
      '/api/refdata/jobs/runs': many('refdata'),
      '/api/booking/jobs/runs': new ApiError(502, null),
    });

    const { data, unavailable } = await api.runs({ job: null, status: null, since: 'x', till: null });

    expect(data.items).toHaveLength(RUNS_LIMIT);
    expect(data.more).toBe(true);
    expect(unavailable).toEqual(['booking']);
  });
});
