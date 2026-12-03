import { describe, expect, it } from 'vitest';

import {
  ago,
  clock,
  duration,
  errorLines,
  health,
  moment,
  moscowDay,
  nextDay,
  periodRange,
  plural,
  result,
  runDuration,
  troubled,
} from './format';

const NOW = new Date('2026-12-03T09:30:00Z'); // 12:30 по Москве

describe('time', () => {
  it('shows Moscow time, with the date for other days', () => {
    expect(moscowDay(new Date('2026-12-02T21:30:00Z'))).toBe('2026-12-03');
    expect(clock(NOW)).toBe('12:30:00');
    expect(moment('2026-12-03T09:00:05Z', NOW)).toBe('12:00:05');
    expect(moment('2026-12-02T09:00:05Z', NOW)).toBe('02.12 12:00:05');
  });

  it('says how long ago', () => {
    const before = (seconds: number) => new Date(NOW.getTime() - seconds * 1000).toISOString();

    expect(ago(before(-5), NOW)).toBe('только что');
    expect(ago(before(30), NOW)).toBe('только что');
    expect(ago(before(50), NOW)).toBe('1 мин назад');
    expect(ago(before(20 * 60), NOW)).toBe('20 мин назад');
    expect(ago(before(3 * 3600), NOW)).toBe('3 ч назад');
    expect(ago(before(50 * 3600), NOW)).toBe('2 дн назад');
  });

  it('says how long a run took', () => {
    expect(duration(0.42)).toBe('0,4 сек');
    expect(duration(12.4)).toBe('12 сек');
    expect(duration(185)).toBe('3 мин 05 сек');
    expect(duration(3720)).toBe('1 ч 02 мин');
    expect(runDuration({ started_at: '2026-12-03T09:00:00Z', finished_at: '2026-12-03T09:00:40Z' }, NOW)).toBe(
      '40 сек',
    );
    expect(runDuration({ started_at: '2026-12-03T09:28:00Z', finished_at: null }, NOW)).toBe('2 мин 00 сек');
  });
});

describe('state', () => {
  it('takes the last run, unless the job is silent', () => {
    expect(health({ silent: true, last: null })).toBe('silent');
    expect(health({ silent: false, last: null })).toBe('idle');
    expect(health({ silent: false, last: { status: 'partial' } as never })).toBe('partial');
    expect(['failed', 'partial', 'interrupted', 'ok', 'silent'].map((s) => troubled(s as never))).toEqual([
      true,
      true,
      true,
      false,
      false,
    ]);
  });
});

describe('words', () => {
  it('chooses the word form for the number', () => {
    const forms = ['запуск', 'запуска', 'запусков'] as const;

    expect([0, 1, 2, 5, 11, 14, 21, 22, 25, 112].map((n) => plural(n, forms))).toEqual([
      'запусков',
      'запуск',
      'запуска',
      'запусков',
      'запусков',
      'запусков',
      'запуск',
      'запуска',
      'запусков',
      'запусков',
    ]);
  });

  it('describes the result and splits errors by line', () => {
    expect(result({ done: 96, failed: 0 }, 'новые бары')).toBe('новые бары: 96');
    expect(result({ done: 96, failed: 2 }, 'новые бары')).toBe('новые бары: 96 · ошибок: 2');
    expect(errorLines({ error: null })).toEqual([]);
    expect(errorLines({ error: 'LQDT: 404\nSU26238: 502' })).toEqual(['LQDT: 404', 'SU26238: 502']);
  });
});

describe('periodRange', () => {
  it('counts back from now or takes whole Moscow days', () => {
    expect(nextDay('2026-12-31')).toBe('2027-01-01');
    expect(periodRange('hour', '', '', NOW)).toEqual({ since: '2026-12-03T08:30:00.000Z', till: null });
    expect(periodRange('day', '', '', NOW).since).toBe('2026-12-02T09:30:00.000Z');
    expect(periodRange('week', '', '', NOW).since).toBe('2026-11-26T09:30:00.000Z');
    expect(periodRange('month', '', '', NOW).since).toBe('2026-11-03T09:30:00.000Z');
    expect(periodRange('custom', '2026-12-01', '2026-12-03', NOW)).toEqual({
      since: '2026-12-01T00:00:00+03:00',
      till: '2026-12-04T00:00:00+03:00',
    });
  });
});
