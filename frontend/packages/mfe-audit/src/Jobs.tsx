import { createApiClient, hasRole, type MicrofrontendProps } from '@am/platform';
import { useMemo } from 'react';

import { jobsApi } from './jobs/api';
import { JobsPage } from './jobs/JobsPage';

/** Монитор фоновых задач (решение 179). Видит только администратор. */
export default function JobsApp({ session }: MicrofrontendProps) {
  const api = useMemo(() => jobsApi(createApiClient(session)), [session]);

  // Сервисы всё равно проверят права; здесь — только чтобы не показывать лишнего.
  if (!hasRole(session, 'admin')) {
    return <p role="alert">Раздел доступен только администратору.</p>;
  }
  return <JobsPage api={api} />;
}
