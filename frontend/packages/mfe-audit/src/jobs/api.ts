import type { ApiClient } from '@am/platform';

/**
 * Журнал фоновых задач (решение 179). Каждый сервис отдаёт свои задачи и запуски:
 * ``/api/<сервис>/jobs`` и ``/api/<сервис>/jobs/runs``. Здесь ответы сводятся в один
 * список; сервис, который не ответил, не мешает остальным — страница о нём предупредит.
 */

export type RunStatus = 'running' | 'ok' | 'partial' | 'failed' | 'interrupted';

export const RUN_STATUSES: readonly RunStatus[] = ['running', 'ok', 'partial', 'failed', 'interrupted'];

export type Service = 'marketdata' | 'refdata' | 'booking';

export const SERVICES: readonly Service[] = ['marketdata', 'refdata', 'booking'];

export const SERVICE_LABELS: Readonly<Record<Service, string>> = {
  marketdata: 'Цены',
  refdata: 'Справочник',
  booking: 'Книга',
};

interface ServiceRun {
  readonly id: number;
  readonly job: string;
  readonly started_at: string;
  readonly finished_at: string | null;
  readonly status: RunStatus;
  readonly done: number;
  readonly failed: number;
  /** Итог словами: «бумаг: 6». */
  readonly note: string | null;
  /** Ошибки по частям работы — по строке на бумагу или фонд. */
  readonly error: string | null;
}

interface ServiceJob {
  readonly id: string;
  readonly title: string;
  readonly schedule: string;
  /** Что задача считает сделанным: «новые бары», «фонды». */
  readonly measure: string;
  /** Когда задача последний раз проверяла, есть ли работа. */
  readonly checked_at: string | null;
  /** Давно не проверяла работу и сейчас не работает: экземпляр сервиса остановлен. */
  readonly silent: boolean;
  readonly last: ServiceRun | null;
  readonly last_ok_at: string | null;
  /** Запуски за последние сутки по итогам. */
  readonly day: { readonly ok: number; readonly partial: number; readonly failed: number };
}

interface ServiceRuns {
  readonly items: readonly ServiceRun[];
  readonly counts: Readonly<Partial<Record<RunStatus, number>>>;
  readonly more: boolean;
}

/** Задача или запуск с сервисом: id задач уникальны только внутри сервиса. */
export interface Job extends ServiceJob {
  readonly service: Service;
  /** «marketdata/iss_candles» — для фильтра и ссылок. */
  readonly key: string;
}

export interface Run extends ServiceRun {
  readonly service: Service;
  readonly key: string;
}

export interface Runs {
  readonly items: readonly Run[];
  /** Сколько запусков с каждым итогом — за период и по задаче, без фильтра по итогу. */
  readonly counts: Readonly<Partial<Record<RunStatus, number>>>;
  /** Запусков больше, чем показано. */
  readonly more: boolean;
}

/** Ответ нескольких сервисов: что получили и кто не ответил. */
export interface Merged<T> {
  readonly data: T;
  readonly unavailable: readonly Service[];
}

export interface RunsFilter {
  /** Ключ задачи «сервис/id»; null — все задачи. */
  readonly job: string | null;
  readonly status: RunStatus | null;
  /** Начало запуска — с этого момента (ISO) и до этого момента, не включая. */
  readonly since: string;
  readonly till: string | null;
}

export const RUNS_LIMIT = 300;

export function jobKey(service: Service, id: string): string {
  return `${service}/${id}`;
}

function splitKey(key: string): [Service, string] {
  const [service, id] = key.split('/') as [Service, string];
  return [service, id];
}

/** Ответы сервисов; все отказали — ошибка первого, чтобы страница её показала. */
async function ask<T>(services: readonly Service[], call: (service: Service) => Promise<T>) {
  const settled = await Promise.allSettled(services.map(call));
  const answered: [Service, T][] = [];
  const unavailable: Service[] = [];
  settled.forEach((result, index) => {
    const service = services[index]!;
    if (result.status === 'fulfilled') {
      answered.push([service, result.value]);
    } else {
      unavailable.push(service);
    }
  });
  if (answered.length === 0) {
    throw (settled[0] as PromiseRejectedResult).reason;
  }
  return { answered, unavailable };
}

export function jobsApi(client: ApiClient) {
  return {
    jobs: async (): Promise<Merged<readonly Job[]>> => {
      const { answered, unavailable } = await ask(SERVICES, (service) =>
        client.get<readonly ServiceJob[]>(`/api/${service}/jobs`),
      );
      const data = answered.flatMap(([service, jobs]) =>
        jobs.map((job) => ({ ...job, service, key: jobKey(service, job.id) })),
      );
      return { data, unavailable };
    },

    runs: async (filter: RunsFilter): Promise<Merged<Runs>> => {
      const selected = filter.job === null ? null : splitKey(filter.job);
      const services = selected === null ? SERVICES : [selected[0]];
      const query = new URLSearchParams({ since: filter.since, limit: String(RUNS_LIMIT) });
      if (selected !== null) {
        query.set('job', selected[1]);
      }
      if (filter.status !== null) {
        query.set('status', filter.status);
      }
      if (filter.till !== null) {
        query.set('till', filter.till);
      }
      const { answered, unavailable } = await ask(services, (service) =>
        client.get<ServiceRuns>(`/api/${service}/jobs/runs?${query.toString()}`),
      );
      const all = answered
        .flatMap(([service, runs]) =>
          runs.items.map((run) => ({ ...run, service, key: `${service}/${run.id}` })),
        )
        .sort((a, b) => Date.parse(b.started_at) - Date.parse(a.started_at));
      const counts: Partial<Record<RunStatus, number>> = {};
      for (const [, runs] of answered) {
        for (const [status, count] of Object.entries(runs.counts) as [RunStatus, number][]) {
          counts[status] = (counts[status] ?? 0) + count;
        }
      }
      const more = all.length > RUNS_LIMIT || answered.some(([, runs]) => runs.more);
      return { data: { items: all.slice(0, RUNS_LIMIT), counts, more }, unavailable };
    },
  };
}

export type JobsApi = ReturnType<typeof jobsApi>;
