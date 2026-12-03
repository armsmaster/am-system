import type { Role } from '@am/platform';
import { render, screen } from '@testing-library/react';
import { MemoryRouter } from 'react-router';
import { afterEach, describe, expect, it, vi } from 'vitest';

import JobsApp from './Jobs';

afterEach(() => {
  vi.unstubAllGlobals();
});

function session(...roles: Role[]) {
  return {
    username: 'admin',
    displayName: 'Админ',
    roles: new Set(roles),
    getAccessToken: () => Promise.resolve('t'),
    logout: () => undefined,
  };
}

describe('JobsApp', () => {
  it('is for the administrator only', () => {
    render(<JobsApp session={session('trading')} basePath="/jobs" />);

    expect(screen.getByRole('alert')).toHaveTextContent('только администратору');
  });

  it('asks every service for its jobs', async () => {
    const fetchMock = vi.fn((url: string) =>
      Promise.resolve(
        new Response(JSON.stringify(url.includes('/runs') ? { items: [], counts: {}, more: false } : [])),
      ),
    );
    vi.stubGlobal('fetch', fetchMock);

    render(
      <MemoryRouter initialEntries={['/jobs']}>
        <JobsApp session={session('admin')} basePath="/jobs" />
      </MemoryRouter>,
    );

    expect(await screen.findByText('Запусков с такими условиями нет.')).toBeInTheDocument();
    expect(screen.getByRole('heading', { name: 'Фоновые задачи' })).toBeInTheDocument();
    expect(fetchMock).toHaveBeenCalledWith('/api/booking/jobs', expect.anything());
  });
});
