import { screen } from '@testing-library/react';
import { describe, expect, it } from 'vitest';

import { RequestOwner } from '@/features/requests/components/RequestOwner';
import { TEST_ADMIN_USER, renderWithProviders } from '@/test/utils';
import type { MediaRequest } from '@/types';

const request: MediaRequest = {
  id: '1',
  type: 'movie',
  title: 'Example',
  year: 2026,
  runtime: 100,
  imdb_id: 'tt1234567',
  poster_url: 'https://example.test/poster.jpg',
  overview: '',
  genres: [],
  status: 'pending',
  created_at: '2026-09-12T00:00:00.000Z',
  updated_at: '2026-09-12T00:00:00.000Z',
};

const user = {
  ...TEST_ADMIN_USER,
  id: 'u-1',
  username: 'viewer',
  display_name: 'Viewer',
  role: 'user' as const,
  can_view_all_requests: false,
  allowed_root_folders: ['/media/tv'],
};

function renderAs(owner: string | null) {
  return renderWithProviders(<RequestOwner request={{ ...request, owner_user_id: owner }} />, {
    auth: { user, isAdmin: false },
  });
}

describe('RequestOwner for a user who is not an admin', () => {
  it('names the user on a request of theirs', () => {
    renderAs('u-1');

    expect(screen.getByText('Viewer')).toBeInTheDocument();
  });

  it('names the owner of a request of another user in their folder', () => {
    renderWithProviders(
      <RequestOwner request={{ ...request, owner_user_id: 'u-2', owner_name: 'Bobby' }} />,
      { auth: { user, isAdmin: false } },
    );

    expect(screen.getByText('Bobby')).toBeInTheDocument();
    expect(screen.queryByText('Another user')).not.toBeInTheDocument();
  });

  it('does not call a request of another user, in their folder, unowned', () => {
    renderAs('u-2');

    expect(screen.getByText('Another user')).toBeInTheDocument();
    expect(screen.queryByText('Unowned')).not.toBeInTheDocument();
  });

  it('calls a request with nobody behind it unowned', () => {
    renderAs(null);

    expect(screen.getByText('Unowned')).toBeInTheDocument();
  });
});
