import type { Job, Run, RunStatus } from './api';

/** Время в журнале — московское, как в остальной системе. */
const MOSCOW = 'Europe/Moscow';
const clockFormat = new Intl.DateTimeFormat('ru-RU', {
  timeZone: MOSCOW,
  hour: '2-digit',
  minute: '2-digit',
  second: '2-digit',
});
const dayFormat = new Intl.DateTimeFormat('ru-RU', { timeZone: MOSCOW, day: '2-digit', month: '2-digit' });
const isoDayFormat = new Intl.DateTimeFormat('en-CA', {
  timeZone: MOSCOW,
  year: 'numeric',
  month: '2-digit',
  day: '2-digit',
});

/** День по Москве: «2026-12-03». */
export function moscowDay(at: Date): string {
  return isoDayFormat.format(at);
}

export function clock(at: Date): string {
  return clockFormat.format(at);
}

/** «12:00:05» — сегодня, «02.12 12:00:05» — в другие дни. */
export function moment(iso: string, now: Date): string {
  const at = new Date(iso);
  return moscowDay(at) === moscowDay(now) ? clock(at) : `${dayFormat.format(at)} ${clock(at)}`;
}

/** «только что», «5 мин назад», «3 ч назад», «2 дн назад». */
export function ago(iso: string, now: Date): string {
  const seconds = Math.max(0, (now.getTime() - Date.parse(iso)) / 1000);
  if (seconds < 45) {
    return 'только что';
  }
  const minutes = Math.max(1, Math.round(seconds / 60));
  if (minutes < 60) {
    return `${minutes} мин назад`;
  }
  const hours = Math.round(minutes / 60);
  if (hours < 24) {
    return `${hours} ч назад`;
  }
  return `${Math.round(hours / 24)} дн назад`;
}

/** «0,4 сек», «12 сек», «3 мин 05 сек», «1 ч 02 мин». */
export function duration(seconds: number): string {
  if (seconds < 10) {
    return `${seconds.toFixed(1).replace('.', ',')} сек`;
  }
  const whole = Math.round(seconds);
  if (whole < 60) {
    return `${whole} сек`;
  }
  const minutes = Math.floor(whole / 60);
  if (minutes < 60) {
    return `${minutes} мин ${String(whole % 60).padStart(2, '0')} сек`;
  }
  return `${Math.floor(minutes / 60)} ч ${String(minutes % 60).padStart(2, '0')} мин`;
}

/** Сколько шёл запуск; идущий — сколько идёт до сих пор. */
export function runDuration(run: Pick<Run, 'started_at' | 'finished_at'>, now: Date): string {
  const end = run.finished_at === null ? now.getTime() : Date.parse(run.finished_at);
  return duration((end - Date.parse(run.started_at)) / 1000);
}

export const STATUS_LABELS: Readonly<Record<RunStatus, string>> = {
  running: 'Идёт',
  ok: 'Успешно',
  partial: 'Частично',
  failed: 'Ошибка',
  interrupted: 'Оборван',
};

/** Что значит итог запуска — в подробностях запуска. */
export const STATUS_HINTS: Readonly<Record<RunStatus, string>> = {
  running: 'Задача работает сейчас.',
  ok: 'Всё сделано без ошибок.',
  partial: 'Часть работы сделана, по части — ошибки. Задача повторит их на следующем шаге.',
  failed: 'Ничего не сделано из-за ошибок. Задача повторит на следующем шаге.',
  interrupted:
    'Запуск оборвался: экземпляр сервиса остановили посередине. Работу заберёт следующий запуск.',
};

/** Состояние задачи на карточке: итог последнего запуска или что запусков нет. */
export type Health = RunStatus | 'silent' | 'idle';

export function health(job: Pick<Job, 'silent' | 'last'>): Health {
  if (job.silent) {
    return 'silent';
  }
  return job.last?.status ?? 'idle';
}

export const HEALTH_LABELS: Readonly<Record<Health, string>> = {
  ...STATUS_LABELS,
  silent: 'Не отвечает',
  idle: 'Ждёт работы',
};

/** Последний запуск с ошибкой — задача требует внимания. */
export function troubled(state: Health): boolean {
  return state === 'failed' || state === 'partial' || state === 'interrupted';
}

/** Форма слова для числа: 1 запуск, 3 запуска, 5 запусков. */
export function plural(count: number, forms: readonly [string, string, string]): string {
  const tens = count % 100;
  const ones = count % 10;
  if (tens >= 11 && tens <= 14) {
    return forms[2];
  }
  if (ones === 1) {
    return forms[0];
  }
  return ones >= 2 && ones <= 4 ? forms[1] : forms[2];
}

/** «новые бары: 96 · ошибок: 2». */
export function result(run: Pick<Run, 'done' | 'failed'>, measure: string): string {
  return run.failed > 0 ? `${measure}: ${run.done} · ошибок: ${run.failed}` : `${measure}: ${run.done}`;
}

/** Ошибки запуска — по строке на бумагу или фонд. */
export function errorLines(run: Pick<Run, 'error'>): readonly string[] {
  return run.error ? run.error.split('\n') : [];
}

export type Period = 'hour' | 'day' | 'week' | 'month' | 'custom';

export const PERIOD_LABELS: Readonly<Record<Period, string>> = {
  hour: 'Час',
  day: 'Сутки',
  week: 'Неделя',
  month: 'Месяц',
  custom: 'Даты',
};

const PERIOD_HOURS: Readonly<Record<Exclude<Period, 'custom'>, number>> = {
  hour: 1,
  day: 24,
  week: 24 * 7,
  month: 24 * 30,
};

export function nextDay(day: string): string {
  const at = new Date(`${day}T00:00:00Z`);
  at.setUTCDate(at.getUTCDate() + 1);
  return at.toISOString().slice(0, 10);
}

/** Начало запусков: за последний час, сутки, неделю, месяц — или с дня по день по Москве. */
export function periodRange(
  period: Period,
  from: string,
  till: string,
  now: Date,
): { readonly since: string; readonly till: string | null } {
  if (period === 'custom') {
    return { since: `${from}T00:00:00+03:00`, till: `${nextDay(till)}T00:00:00+03:00` };
  }
  return { since: new Date(now.getTime() - PERIOD_HOURS[period] * 3_600_000).toISOString(), till: null };
}
