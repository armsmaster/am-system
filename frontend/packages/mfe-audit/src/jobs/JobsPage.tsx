import { Drawer, FilterChips, LoadedView, PageHeader, useLoad, type Choice } from '@am/ui';
import { useCallback, useEffect, useMemo, useState, type KeyboardEvent } from 'react';
import { useSearchParams } from 'react-router';

import {
  jobKey,
  RUN_STATUSES,
  RUNS_LIMIT,
  SERVICE_LABELS,
  SERVICES,
  type Job,
  type JobsApi,
  type Run,
  type RunStatus,
  type Service,
} from './api';
import {
  ago,
  clock,
  errorLines,
  health,
  HEALTH_LABELS,
  moment,
  moscowDay,
  PERIOD_LABELS,
  periodRange,
  plural,
  result,
  runDuration,
  STATUS_HINTS,
  STATUS_LABELS,
  troubled,
  type Health,
  type Period,
} from './format';

const systemNow = () => new Date();

const PERIODS = Object.keys(PERIOD_LABELS) as Period[];

function asPeriod(value: string | null): Period {
  return PERIODS.find((p) => p === value) ?? 'day';
}

function asStatus(value: string | null): RunStatus | null {
  return RUN_STATUSES.find((s) => s === value) ?? null;
}

/**
 * Монитор фоновых задач (решение 179): карточки задач всех сервисов — жива ли, чем
 * кончился последний запуск, сколько запусков за сутки, — и запуски с фильтрами по задаче,
 * итогу и периоду. Фильтры — в адресе страницы: ссылкой можно поделиться.
 */
export function JobsPage({
  api,
  now = systemNow,
  refreshSeconds = 30,
}: {
  readonly api: JobsApi;
  readonly now?: () => Date;
  readonly refreshSeconds?: number;
}) {
  const [params, setParams] = useSearchParams();
  const job = params.get('job');
  const status = asStatus(params.get('status'));
  const period = asPeriod(params.get('period'));
  const today = moscowDay(now());
  const from = params.get('from') ?? today;
  const till = params.get('till') ?? from;
  const [auto, setAuto] = useState(true);
  const [opened, setOpened] = useState<Run | null>(null);
  const [updated, setUpdated] = useState<Date | null>(null);

  const update = (changes: Readonly<Record<string, string | null>>) => {
    const next = new URLSearchParams(params);
    for (const [name, value] of Object.entries(changes)) {
      if (value === null) {
        next.delete(name);
      } else {
        next.set(name, value);
      }
    }
    setParams(next);
  };

  const loadJobs = useCallback(() => api.jobs(), [api]);
  const loadRuns = useCallback(
    () => api.runs({ job, status, ...periodRange(period, from, till, now()) }),
    [api, job, status, period, from, till, now],
  );
  const [jobs, reloadJobs] = useLoad(loadJobs);
  const [runs, reloadRuns] = useLoad(loadRuns);

  useEffect(() => {
    if (jobs.status === 'ready') {
      setUpdated(now());
    }
  }, [jobs, now]);

  const refresh = useCallback(() => {
    reloadJobs();
    reloadRuns();
  }, [reloadJobs, reloadRuns]);

  useEffect(() => {
    if (!auto) {
      return undefined;
    }
    const timer = setInterval(refresh, refreshSeconds * 1000);
    return () => clearInterval(timer);
  }, [auto, refresh, refreshSeconds]);

  const known = jobs.status === 'ready' ? jobs.data.data : [];
  const byKey = useMemo(() => new Map(known.map((j) => [j.key, j])), [known]);
  const counts = runs.status === 'ready' ? runs.data.data.counts : {};
  const total = Object.values(counts).reduce((sum, n) => sum + n, 0);
  const statusChoices: Choice<RunStatus | 'all'>[] = [
    { value: 'all', label: 'Все', count: total },
    ...RUN_STATUSES.map((s) => ({ value: s, label: STATUS_LABELS[s], count: counts[s] ?? 0 })),
  ];
  const periodChoices: Choice<Period>[] = PERIODS.map((value) => ({ value, label: PERIOD_LABELS[value] }));
  const current = now();

  return (
    <section className="jobs-page">
      <PageHeader
        title="Фоновые задачи"
        actions={
          <>
            {updated && <span className="muted jobs-updated">обновлено в {clock(updated)}</span>}
            <button
              type="button"
              className="toggle-pill"
              aria-pressed={auto}
              title={`Обновлять каждые ${refreshSeconds} секунд`}
              onClick={() => setAuto((on) => !on)}
            >
              Автообновление
            </button>
            <button type="button" onClick={refresh}>
              Обновить
            </button>
          </>
        }
      />
      <p className="muted jobs-lead">
        Загрузки, сверки и пересчёты, которые сервисы выполняют сами. Задача, которой нечего делать,
        запуск не записывает — видно только, когда она последний раз проверяла работу. Исключение —
        первый запуск после сбоя: по нему видно, что задача снова работает.
      </p>

      <LoadedView state={jobs}>
        {({ data, unavailable }) => (
          <>
            <Unavailable services={unavailable} />
            <Summary jobs={data} />
            <div className="job-cards">
              {data.map((item) => (
                <JobCard
                  key={item.key}
                  job={item}
                  now={current}
                  selected={item.key === job}
                  onSelect={() => update({ job: item.key === job ? null : item.key })}
                />
              ))}
            </div>
          </>
        )}
      </LoadedView>

      <h2 className="runs-title">Запуски</h2>
      <div className="toolbar runs-toolbar">
        <select aria-label="Задача" value={job ?? ''} onChange={(e) => update({ job: e.target.value || null })}>
          <option value="">Все задачи</option>
          {SERVICES.map((service) => (
            <JobOptions key={service} service={service} jobs={known} />
          ))}
        </select>
        <FilterChips
          label="Период"
          choices={periodChoices}
          value={period}
          onChange={(next) =>
            update(
              next === 'custom'
                ? { period: next, from, till }
                : { period: next === 'day' ? null : next, from: null, till: null },
            )
          }
        />
        {period === 'custom' && (
          <span className="period-dates">
            <input
              type="date"
              aria-label="С даты"
              value={from}
              max={till}
              onChange={(e) => e.target.value && update({ from: e.target.value })}
            />
            —
            <input
              type="date"
              aria-label="По дату"
              value={till}
              min={from}
              onChange={(e) => e.target.value && update({ till: e.target.value })}
            />
          </span>
        )}
      </div>
      <FilterChips
        label="Итог"
        choices={statusChoices}
        value={status ?? 'all'}
        onChange={(next) => update({ status: next === 'all' ? null : next })}
      />
      <LoadedView state={runs}>
        {({ data }) => (
          <>
            <RunsTable runs={data.items} jobs={byKey} now={current} onOpen={setOpened} />
            {data.more && (
              <p className="muted note">
                Показаны последние {RUNS_LIMIT} запусков — сузьте период или выберите задачу.
              </p>
            )}
          </>
        )}
      </LoadedView>
      <p className="muted note">Запуски хранятся 30 дней. Время — московское.</p>

      <Drawer title="Запуск задачи" open={opened !== null} onClose={() => setOpened(null)}>
        {opened && <RunDetails run={opened} job={byKey.get(jobKey(opened.service, opened.job))} now={current} />}
      </Drawer>
    </section>
  );
}

function JobOptions({ service, jobs }: { readonly service: Service; readonly jobs: readonly Job[] }) {
  const own = jobs.filter((j) => j.service === service);
  if (own.length === 0) {
    return null;
  }
  return (
    <optgroup label={SERVICE_LABELS[service]}>
      {own.map((j) => (
        <option key={j.key} value={j.key}>
          {j.title}
        </option>
      ))}
    </optgroup>
  );
}

function Unavailable({ services }: { readonly services: readonly Service[] }) {
  if (services.length === 0) {
    return null;
  }
  const names = services.map((s) => `«${SERVICE_LABELS[s]}»`).join(', ');
  return (
    <p role="alert" className="notice notice-warning">
      {services.length === 1 ? `Не ответил сервис ${names}: его задач` : `Не ответили сервисы ${names}: их задач`}{' '}
      здесь нет. Обновите страницу позже.
    </p>
  );
}

/** Сводка: сколько задач, сколько не отвечают и сколько с ошибкой в последнем запуске. */
function Summary({ jobs }: { readonly jobs: readonly Job[] }) {
  const states = jobs.map(health);
  const silent = states.filter((s) => s === 'silent').length;
  const troubles = states.filter(troubled).length;
  const day = jobs.reduce(
    (sum, j) => ({ all: sum.all + j.day.ok + j.day.partial + j.day.failed, bad: sum.bad + j.day.partial + j.day.failed }),
    { all: 0, bad: 0 },
  );
  return (
    <dl className="tiles job-tiles">
      <div className="tile">
        <dt>Задачи</dt>
        <dd>{jobs.length}</dd>
      </div>
      <div className={silent > 0 ? 'tile tile-danger' : 'tile'}>
        <dt>Не отвечают</dt>
        <dd>{silent}</dd>
      </div>
      <div className={troubles > 0 ? 'tile tile-warning' : 'tile'}>
        <dt>Последний запуск с ошибкой</dt>
        <dd>{troubles}</dd>
      </div>
      <div className="tile">
        <dt>Запусков за сутки</dt>
        <dd>
          {day.all}
          {day.bad > 0 && <span className="subline"> · с ошибками {day.bad}</span>}
        </dd>
      </div>
    </dl>
  );
}

function StatusPill({ state }: { readonly state: Health }) {
  return <span className={`pill run-${state}`}>{HEALTH_LABELS[state]}</span>;
}

/** Карточка задачи; щелчок — запуски этой задачи в таблице ниже, второй щелчок — все. */
function JobCard({
  job,
  now,
  selected,
  onSelect,
}: {
  readonly job: Job;
  readonly now: Date;
  readonly selected: boolean;
  readonly onSelect: () => void;
}) {
  const state = health(job);
  const { ok, partial, failed } = job.day;
  const total = ok + partial + failed;
  return (
    <button
      type="button"
      className={`job-card health-${state}`}
      aria-pressed={selected}
      aria-label={`${job.title} — ${HEALTH_LABELS[state]}`}
      onClick={onSelect}
    >
      <span className="job-card-head">
        <span className="job-dot" aria-hidden="true" />
        <span className="job-title">{job.title}</span>
        <span className="job-service">{SERVICE_LABELS[job.service]}</span>
      </span>
      <span className="job-schedule">{job.schedule}</span>
      <span className="job-last">
        <StatusPill state={state} />
        {job.last && (
          <span className="muted">
            {moment(job.last.started_at, now)} · {ago(job.last.started_at, now)}
          </span>
        )}
      </span>
      {job.last && <span className="job-result">{result(job.last, job.measure)}</span>}
      {job.last && job.last.status !== 'ok' && (
        <span className="subline">
          {job.last_ok_at ? `успешный запуск — ${ago(job.last_ok_at, now)}` : 'успешных запусков не было'}
        </span>
      )}
      <span className="day-bar" aria-hidden="true">
        {ok > 0 && <span className="day-ok" style={{ flexGrow: ok }} />}
        {partial > 0 && <span className="day-partial" style={{ flexGrow: partial }} />}
        {failed > 0 && <span className="day-failed" style={{ flexGrow: failed }} />}
      </span>
      <span className="job-foot">
        <span>
          за сутки: {total} {plural(total, ['запуск', 'запуска', 'запусков'])}
          {partial + failed > 0 && `, с ошибками ${partial + failed}`}
        </span>
        <span>{job.checked_at ? `проверка ${ago(job.checked_at, now)}` : 'проверок не было'}</span>
      </span>
    </button>
  );
}

function RunsTable({
  runs,
  jobs,
  now,
  onOpen,
}: {
  readonly runs: readonly Run[];
  readonly jobs: ReadonlyMap<string, Job>;
  readonly now: Date;
  readonly onOpen: (run: Run) => void;
}) {
  if (runs.length === 0) {
    return <p className="muted runs-empty">Запусков с такими условиями нет.</p>;
  }
  return (
    <table className="data runs-table">
      <thead>
        <tr>
          <th>Начало</th>
          <th>Задача</th>
          <th>Итог</th>
          <th className="num">Длительность</th>
          <th>Сделано</th>
          <th>Подробности</th>
        </tr>
      </thead>
      <tbody>
        {runs.map((run) => {
          const job = jobs.get(jobKey(run.service, run.job));
          const [firstError] = errorLines(run);
          const open = () => onOpen(run);
          const press = (event: KeyboardEvent) => {
            if (event.key === 'Enter') {
              open();
            }
          };
          return (
            <tr key={run.key} className="link-row" tabIndex={0} onClick={open} onKeyDown={press}>
              <td className="num-time">{moment(run.started_at, now)}</td>
              <td>
                {job?.title ?? run.job}
                <div className="subline">{SERVICE_LABELS[run.service]}</div>
              </td>
              <td>
                <StatusPill state={run.status} />
              </td>
              <td className="num">{runDuration(run, now)}</td>
              <td>{result(run, job?.measure ?? 'сделано')}</td>
              <td className="run-brief">
                {run.note && <div>{run.note}</div>}
                {firstError && <div className="run-error-line">{firstError}</div>}
              </td>
            </tr>
          );
        })}
      </tbody>
    </table>
  );
}

function RunDetails({ run, job, now }: { readonly run: Run; readonly job: Job | undefined; readonly now: Date }) {
  const lines = errorLines(run);
  return (
    <div className="run-details">
      <p>
        <StatusPill state={run.status} /> <span className="muted">{STATUS_HINTS[run.status]}</span>
      </p>
      <dl className="facts">
        <dt>Задача</dt>
        <dd>
          {job?.title ?? run.job} <span className="muted">· {SERVICE_LABELS[run.service]}</span>
        </dd>
        <dt>Начало</dt>
        <dd>{moment(run.started_at, now)}</dd>
        <dt>Конец</dt>
        <dd>{run.finished_at ? moment(run.finished_at, now) : '—'}</dd>
        <dt>Длительность</dt>
        <dd>{runDuration(run, now)}</dd>
        <dt>Сделано</dt>
        <dd>{result(run, job?.measure ?? 'сделано')}</dd>
        {run.note && (
          <>
            <dt>Итог словами</dt>
            <dd>{run.note}</dd>
          </>
        )}
      </dl>
      {lines.length > 0 && (
        <>
          <h3>Ошибки</h3>
          <ul className="run-errors">
            {lines.map((line, index) => (
              <li key={index}>{line}</li>
            ))}
          </ul>
        </>
      )}
    </div>
  );
}
