import { notifications } from '@mantine/notifications';
import { act, screen, waitFor } from '@testing-library/react';
import userEvent from '@testing-library/user-event';
import { afterEach, beforeEach, describe, expect, it, vi } from 'vitest';

import { AddRequestPage } from '@/features/discover/pages/AddRequestPage';
import { apiRequest } from '@/lib/api/client';
import i18n from '@/lib/i18n';
import { renderWithProviders } from '@/test/utils';
import type { AddRequestResponse, MediaSearchResult, RootFolder, SeasonOption } from '@/types';

vi.mock('@/lib/api/client', async () => {
  const actual = await vi.importActual<typeof import('@/lib/api/client')>('@/lib/api/client');
  return { ...actual, apiRequest: vi.fn() };
});

const seriesResult: MediaSearchResult = {
  type: 'series',
  provider_id: 121361,
  title: 'Game of Thrones',
  year: 2011,
  overview: 'Noble families fight for control.',
  poster_url: null,
  in_library: false,
  library_id: null,
  requested_seasons: [],
  request_id: null,
  request_status: null,
};

const knownSeries: MediaSearchResult = {
  ...seriesResult,
  provider_id: 371980,
  title: 'Severance',
  year: 2022,
  in_library: true,
  library_id: 12,
  requested_seasons: [1],
};

const movieResult: MediaSearchResult = {
  type: 'movie',
  provider_id: 329865,
  title: 'Arrival',
  year: 2016,
  overview: 'A linguist meets alien visitors.',
  poster_url: null,
  in_library: false,
  library_id: null,
  requested_seasons: [],
  request_id: null,
  request_status: null,
};

const FOLDERS: Record<'series' | 'movie', RootFolder[]> = {
  series: [
    { path: '/media/tv', free_space: 1024 ** 4 },
    { path: '/media/tv-4k', free_space: 512 * 1024 ** 3 },
  ],
  movie: [{ path: '/media/movies', free_space: 1024 ** 4 }],
};

const seasons = (...options: Partial<SeasonOption>[]): SeasonOption[] =>
  options.map((option, index) => ({
    season_number: option.season_number ?? index + 1,
    monitored: option.monitored ?? false,
    requested: option.requested ?? false,
    downloaded: option.downloaded ?? false,
    request_id: option.request_id ?? null,
  }));

interface RouteStubs {
  results?: MediaSearchResult[];
  /** Results to answer with per requested language, for localized searches. */
  resultsByLanguage?: Record<string, MediaSearchResult[]>;
  folders?: RootFolder[];
  seasons?: SeasonOption[];
  inLibrary?: boolean;
  monitorNewSeasons?: boolean;
  searchError?: Error;
  added?: Partial<AddRequestResponse>;
}

/** Answers each discover endpoint by path, the way the real client hits them. */
const stubRoutes = ({
  results = [],
  resultsByLanguage,
  folders,
  seasons: seasonOptions = [],
  inLibrary = false,
  monitorNewSeasons = false,
  searchError,
  added,
}: RouteStubs) => {
  vi.mocked(apiRequest).mockImplementation((path: string, options = {}) => {
    if (path === '/discover/search') {
      if (searchError) {
        return Promise.reject(searchError);
      }
      const language = String(options.query?.lang ?? '');
      return Promise.resolve({
        results: resultsByLanguage?.[language] ?? results,
      } as never);
    }
    if (path === '/discover/root-folders') {
      // Sonarr and Radarr have separate libraries, so the type decides the paths.
      const type = options.query?.type === 'movie' ? 'movie' : 'series';
      return Promise.resolve({ folders: folders ?? FOLDERS[type] } as never);
    }
    if (path.endsWith('/seasons')) {
      return Promise.resolve({
        tvdb_id: 1,
        in_library: inLibrary,
        library_id: inLibrary ? 12 : null,
        monitor_new_seasons: monitorNewSeasons,
        seasons: seasonOptions,
      } as never);
    }
    if (path === '/discover/requests') {
      return Promise.resolve({
        requests: [],
        skipped: [],
        ...added,
      } as never);
    }
    throw new Error(`unexpected path ${path}`);
  });
};

const search = async (term = 'thrones') => {
  await userEvent.type(screen.getByRole('searchbox'), term);
  await userEvent.click(screen.getByRole('button', { name: 'Search' }));
};

describe('AddRequestPage', () => {
  beforeEach(() => {
    vi.mocked(apiRequest).mockReset();
  });

  afterEach(async () => {
    await act(async () => {
      await i18n.changeLanguage('en');
    });
  });

  it('searches only on submit, so a partial term never reaches the provider', async () => {
    stubRoutes({ results: [seriesResult] });

    renderWithProviders(<AddRequestPage />);

    await userEvent.type(screen.getByRole('searchbox'), 'thro');
    expect(apiRequest).not.toHaveBeenCalled();

    await userEvent.click(screen.getByRole('button', { name: 'Search' }));

    expect(await screen.findByText('Game of Thrones')).toBeInTheDocument();
    // No type: not knowing whether a title is a movie or a series is the point.
    expect(apiRequest).toHaveBeenCalledWith(
      '/discover/search',
      expect.objectContaining({ query: { q: 'thro', lang: 'en' } }),
    );
  });

  it('credits the metadata providers', () => {
    renderWithProviders(<AddRequestPage />);

    expect(screen.getByRole('link', { name: 'TheTVDB' })).toHaveAttribute(
      'href',
      'https://thetvdb.com',
    );
    expect(screen.getByRole('link', { name: 'TMDB' })).toHaveAttribute(
      'href',
      'https://www.themoviedb.org',
    );
    expect(screen.getByText(/not endorsed or certified by TMDB/)).toBeInTheDocument();
  });

  it('searches movies and series together, splitting the two into tabs', async () => {
    stubRoutes({ results: [seriesResult, movieResult] });

    renderWithProviders(<AddRequestPage />);
    await search();

    expect(await screen.findByText('Game of Thrones')).toBeInTheDocument();
    expect(screen.getByText(/📺 Series/)).toBeInTheDocument();
    // The other kind is a tab away rather than mixed into the same grid.
    expect(screen.queryByText('Arrival')).not.toBeInTheDocument();

    await userEvent.click(screen.getByRole('tab', { name: /Movies/ }));

    expect(await screen.findByText('Arrival')).toBeInTheDocument();
    expect(screen.getByText(/🎬 Movie/)).toBeInTheDocument();
    expect(screen.queryByText('Game of Thrones')).not.toBeInTheDocument();
  });

  it('opens the tab holding the result most likely to be the one wanted', async () => {
    /*
     * The provider ranks both kinds into one list, so the kind that took the
     * top spot is the kind the term was about. Landing on the other tab hides
     * the best hit behind a click.
     */
    stubRoutes({ results: [movieResult, seriesResult] });

    renderWithProviders(<AddRequestPage />);
    await search('arrival');

    expect(await screen.findByText('Arrival')).toBeInTheDocument();
    expect(screen.getByRole('tab', { name: /Movies/ })).toHaveAttribute('aria-selected', 'true');
    expect(screen.getByRole('tab', { name: /Shows/ })).toHaveAttribute('aria-selected', 'false');
  });

  it('counts each kind on its tab, and offers no empty one to click', async () => {
    stubRoutes({ results: [seriesResult, knownSeries] });

    renderWithProviders(<AddRequestPage />);
    await search();

    const shows = await screen.findByRole('tab', { name: /Shows/ });
    expect(shows).toHaveTextContent('2');
    expect(shows).toBeEnabled();

    const movies = screen.getByRole('tab', { name: /Movies/ });
    expect(movies).toHaveTextContent('0');
    expect(movies).toBeDisabled();
  });

  it('re-picks the tab for each new search rather than keeping the last choice', async () => {
    stubRoutes({ results: [movieResult, seriesResult] });

    renderWithProviders(<AddRequestPage />);
    await search('arrival');

    // The movie took the top spot, so Movies opens; the reader moves to Shows.
    expect(await screen.findByText('Arrival')).toBeInTheDocument();
    await userEvent.click(screen.getByRole('tab', { name: /Shows/ }));
    expect(await screen.findByText('Game of Thrones')).toBeInTheDocument();

    // A different term, so a fresh search rather than the cached one.
    await userEvent.clear(screen.getByRole('searchbox'));
    await search('thrones');

    expect(await screen.findByText('Arrival')).toBeInTheDocument();
    expect(screen.getByRole('tab', { name: /Movies/ })).toHaveAttribute('aria-selected', 'true');
  });

  it('offers no way to search one kind on its own', async () => {
    /* The tabs split what came back; the search itself stays over both kinds. */
    stubRoutes({ results: [seriesResult, movieResult] });

    renderWithProviders(<AddRequestPage />);
    await search();

    expect(await screen.findByText('Game of Thrones')).toBeInTheDocument();
    expect(apiRequest).toHaveBeenCalledWith(
      '/discover/search',
      expect.objectContaining({ query: { q: 'thrones', lang: 'en' } }),
    );
  });

  it('asks the provider for the language the UI is in', async () => {
    stubRoutes({
      resultsByLanguage: {
        en: [seriesResult],
        ru: [{ ...seriesResult, title: 'Игра престолов' }],
      },
    });

    renderWithProviders(<AddRequestPage />);
    await search();

    expect(await screen.findByText('Game of Thrones')).toBeInTheDocument();

    await act(async () => {
      await i18n.changeLanguage('ru');
    });

    expect(await screen.findByText('Игра престолов')).toBeInTheDocument();
    expect(apiRequest).toHaveBeenCalledWith(
      '/discover/search',
      expect.objectContaining({ query: { q: 'thrones', lang: 'ru' } }),
    );
  });

  it('marks results Sonarr already holds and the seasons already requested', async () => {
    stubRoutes({ results: [seriesResult, knownSeries] });

    renderWithProviders(<AddRequestPage />);
    await search();

    expect(await screen.findByText('Severance')).toBeInTheDocument();
    expect(screen.getByText('In library')).toBeInTheDocument();
    expect(screen.getByText('Requested: Season 1')).toBeInTheDocument();
  });

  it('locks the seasons that already have a request', async () => {
    stubRoutes({
      results: [knownSeries],
      inLibrary: true,
      seasons: seasons(
        { season_number: 1, requested: true, request_id: 'req-1' },
        { season_number: 2 },
      ),
    });

    renderWithProviders(<AddRequestPage />);
    await search();

    await userEvent.click(await screen.findByRole('button', { name: 'Choose seasons' }));

    const requested = await screen.findByRole('checkbox', { name: /Season 1/ });
    expect(requested).toBeChecked();
    expect(requested).toBeDisabled();

    const available = screen.getByRole('checkbox', { name: /Season 2/ });
    expect(available).not.toBeChecked();
    expect(available).toBeEnabled();
  });

  it('shows a season Sonarr monitors as taken even without a request of ours', async () => {
    /*
     * A monitored season that is already complete never goes missing, so it
     * never becomes a request. Reading that as "not monitored" contradicted
     * both Sonarr and our own manage-seasons modal.
     */
    stubRoutes({
      results: [knownSeries],
      inLibrary: true,
      seasons: seasons(
        { season_number: 1, monitored: true, downloaded: true },
        { season_number: 2, monitored: false },
      ),
    });

    renderWithProviders(<AddRequestPage />);
    await search();

    await userEvent.click(await screen.findByRole('button', { name: 'Choose seasons' }));

    const monitored = await screen.findByRole('checkbox', { name: /Season 1/ });
    expect(monitored).toBeChecked();
    expect(monitored).toBeDisabled();
    expect(screen.getByText('Already downloaded in full')).toBeInTheDocument();

    const available = screen.getByRole('checkbox', { name: /Season 2/ });
    expect(available).not.toBeChecked();
    expect(available).toBeEnabled();
  });

  it('does not call a monitored season downloaded before it has aired', async () => {
    /*
     * A season Sonarr took on for a later date holds no episode and is missing
     * none either, so it has no request of ours and is locked all the same.
     * Saying it is downloaded would be a plain untruth.
     */
    stubRoutes({
      results: [knownSeries],
      inLibrary: true,
      seasons: seasons(
        { season_number: 1, monitored: true, downloaded: true },
        { season_number: 2, monitored: true, downloaded: false },
      ),
    });

    renderWithProviders(<AddRequestPage />);
    await search();

    await userEvent.click(await screen.findByRole('button', { name: 'Choose seasons' }));

    expect(await screen.findByText('Sonarr will fetch this one as it airs')).toBeInTheDocument();
    expect(screen.getByRole('checkbox', { name: /Season 2/ })).toBeDisabled();
  });

  it('asks only for the seasons Sonarr does not already monitor', async () => {
    stubRoutes({
      results: [knownSeries],
      inLibrary: true,
      seasons: seasons(
        { season_number: 1, monitored: true },
        { season_number: 2 },
        { season_number: 3 },
      ),
    });

    renderWithProviders(<AddRequestPage />);
    await search();

    await userEvent.click(await screen.findByRole('button', { name: 'Choose seasons' }));
    await userEvent.click(await screen.findByRole('button', { name: 'Select all' }));
    await userEvent.click(screen.getByRole('button', { name: 'Add request' }));

    await waitFor(() =>
      expect(apiRequest).toHaveBeenCalledWith(
        '/discover/requests',
        expect.objectContaining({
          body: expect.objectContaining({ season_numbers: [2, 3] }),
        }),
      ),
    );
  });

  describe('what it says came of adding', () => {
    const addMovie = async (added: Partial<AddRequestResponse>) => {
      const show = vi.spyOn(notifications, 'show');
      show.mockClear();
      stubRoutes({ results: [{ ...movieResult, in_library: true, library_id: 31 }], added });
      renderWithProviders(<AddRequestPage />);
      await search();
      await userEvent.click(await screen.findByRole('button', { name: 'Request' }));
      await userEvent.click(await screen.findByRole('button', { name: 'Add request' }));
      await waitFor(() => expect(show).toHaveBeenCalled());
      return show.mock.calls.map(([{ message, color }]) => [message, color]);
    };
    const requests = [{ id: 'req-1' }] as AddRequestResponse['requests'];

    it('counts the requests', async () => {
      expect(await addMovie({ requests })).toEqual([['Added 1 request', 'teal']]);
    });

    it.each([
      ['already_in_library', 'This is already in the library'],
      ['already_requested', 'This has already been requested'],
    ] as const)('does not pass off as done what was %s', async (reason, message) => {
      const skipped = [{ season_number: null, reason }];

      expect(await addMovie({ skipped })).toEqual([[message, 'yellow']]);
    });

    it('tells the seasons it skipped from those it added', async () => {
      const skipped: AddRequestResponse['skipped'] = [
        { season_number: 0, reason: 'already_requested' },
        { season_number: 2, reason: 'already_in_library' },
        { season_number: 4, reason: 'already_requested' },
      ];

      expect(await addMovie({ requests, skipped })).toEqual([
        ['Seasons already in the library: 2', 'yellow'],
        ['Seasons already requested: 0, 4', 'yellow'],
        ['Added 1 request', 'teal'],
      ]);
    });

    it('answers in Russian too', async () => {
      await act(async () => {
        await i18n.changeLanguage('ru');
      });
      const say = (key: string) => i18n.t(`discover.skipped.${key}`, { seasons: '2, 4' });

      expect(say('already_in_library')).toBe('Это уже есть в библиотеке');
      expect(say('already_requested')).toBe('Это уже запрошено');
      expect(say('seasons_already_in_library')).toBe('Сезоны, которые уже есть в библиотеке: 2, 4');
      expect(say('seasons_already_requested')).toBe('Сезоны, которые уже запрошены: 2, 4');
    });
  });

  it('has no season to add for a series Sonarr already covers entirely', async () => {
    stubRoutes({
      results: [knownSeries],
      inLibrary: true,
      seasons: seasons(
        { season_number: 1, monitored: true },
        { season_number: 2, monitored: true },
      ),
    });

    renderWithProviders(<AddRequestPage />);
    await search();

    await userEvent.click(await screen.findByRole('button', { name: 'Choose seasons' }));

    expect(await screen.findByText(/Sonarr already covers every season/)).toBeInTheDocument();
    expect(screen.getByRole('button', { name: 'Add request' })).toBeDisabled();
  });

  it('still takes a new-seasons change for a series Sonarr already covers entirely', async () => {
    /*
     * Future seasons are the one thing left to say about such a series, and
     * needing a season to submit made it impossible to say it from here.
     */
    stubRoutes({
      results: [knownSeries],
      inLibrary: true,
      seasons: seasons(
        { season_number: 1, monitored: true },
        { season_number: 2, monitored: true },
      ),
    });

    renderWithProviders(<AddRequestPage />);
    await search();

    await userEvent.click(await screen.findByRole('button', { name: 'Choose seasons' }));
    await userEvent.click(await screen.findByRole('checkbox', { name: /New seasons/ }));
    await userEvent.click(screen.getByRole('button', { name: 'Save monitoring' }));

    await waitFor(() =>
      expect(apiRequest).toHaveBeenCalledWith(
        '/discover/requests',
        expect.objectContaining({
          body: expect.objectContaining({ season_numbers: [], monitor_new_seasons: true }),
        }),
      ),
    );
  });

  it('will not submit a library series whose new-seasons box is left as it was', async () => {
    stubRoutes({
      results: [knownSeries],
      inLibrary: true,
      monitorNewSeasons: true,
      seasons: seasons({ season_number: 1, monitored: true }),
    });

    renderWithProviders(<AddRequestPage />);
    await search();

    await userEvent.click(await screen.findByRole('button', { name: 'Choose seasons' }));

    const newSeasons = await screen.findByRole('checkbox', { name: /New seasons/ });
    expect(screen.getByRole('button', { name: 'Add request' })).toBeDisabled();

    // Off and back on again asks for nothing, so it is nothing to submit.
    await userEvent.click(newSeasons);
    expect(await screen.findByRole('button', { name: 'Save monitoring' })).toBeEnabled();

    await userEvent.click(newSeasons);
    expect(await screen.findByRole('button', { name: 'Add request' })).toBeDisabled();
  });

  it('asks Sonarr for future seasons when the box is ticked', async () => {
    stubRoutes({
      results: [seriesResult],
      seasons: seasons({ season_number: 1 }),
    });

    renderWithProviders(<AddRequestPage />);
    await search();

    await userEvent.click(await screen.findByRole('button', { name: 'Choose seasons' }));
    await userEvent.click(await screen.findByRole('checkbox', { name: /Season 1/ }));
    await userEvent.click(screen.getByRole('checkbox', { name: /New seasons/ }));
    await userEvent.click(screen.getByRole('button', { name: 'Add request' }));

    await waitFor(() =>
      expect(apiRequest).toHaveBeenCalledWith(
        '/discover/requests',
        expect.objectContaining({
          body: expect.objectContaining({ monitor_new_seasons: true }),
        }),
      ),
    );
  });

  it('keeps the future seasons a library series is already set to take', async () => {
    /* Starting the box unticked would switch them off as a side effect. */
    stubRoutes({
      results: [knownSeries],
      inLibrary: true,
      monitorNewSeasons: true,
      seasons: seasons({ season_number: 1 }, { season_number: 2 }),
    });

    renderWithProviders(<AddRequestPage />);
    await search();

    await userEvent.click(await screen.findByRole('button', { name: 'Choose seasons' }));

    expect(await screen.findByRole('checkbox', { name: /New seasons/ })).toBeChecked();
  });

  it('will not submit a series until a season is picked', async () => {
    stubRoutes({
      results: [seriesResult],
      seasons: seasons({ season_number: 1 }, { season_number: 2 }),
    });

    renderWithProviders(<AddRequestPage />);
    await search();

    await userEvent.click(await screen.findByRole('button', { name: 'Choose seasons' }));

    const confirm = await screen.findByRole('button', { name: 'Add request' });
    expect(confirm).toBeDisabled();

    await userEvent.click(screen.getByRole('checkbox', { name: /Season 2/ }));

    expect(confirm).toBeEnabled();
  });

  it('sends the picked seasons and folder, and nothing else', async () => {
    stubRoutes({
      results: [seriesResult],
      seasons: seasons({ season_number: 1 }, { season_number: 2 }, { season_number: 3 }),
    });

    renderWithProviders(<AddRequestPage />);
    await search();

    await userEvent.click(await screen.findByRole('button', { name: 'Choose seasons' }));
    await userEvent.click(await screen.findByRole('checkbox', { name: /Season 1/ }));
    await userEvent.click(screen.getByRole('checkbox', { name: /Season 3/ }));
    await userEvent.click(screen.getByRole('button', { name: 'Add request' }));

    await waitFor(() =>
      expect(apiRequest).toHaveBeenCalledWith('/discover/requests', {
        method: 'POST',
        body: {
          type: 'series',
          provider_id: 121361,
          // The first folder is offered as the default, so it needs no click.
          root_folder_path: '/media/tv',
          season_numbers: [1, 3],
          monitor_new_seasons: false,
        },
      }),
    );
  });

  it('adds every season at once when asked to', async () => {
    stubRoutes({
      results: [seriesResult],
      seasons: seasons({ season_number: 1 }, { season_number: 2 }, { season_number: 3 }),
    });

    renderWithProviders(<AddRequestPage />);
    await search();

    await userEvent.click(await screen.findByRole('button', { name: 'Choose seasons' }));
    await userEvent.click(await screen.findByRole('button', { name: 'Select all' }));
    await userEvent.click(screen.getByRole('button', { name: 'Add request' }));

    await waitFor(() =>
      expect(apiRequest).toHaveBeenCalledWith(
        '/discover/requests',
        expect.objectContaining({
          body: expect.objectContaining({ season_numbers: [1, 2, 3] }),
        }),
      ),
    );
  });

  it('does not offer the specials, which are rarely what a request means', async () => {
    stubRoutes({
      results: [seriesResult],
      seasons: seasons({ season_number: 0 }, { season_number: 1 }),
    });

    renderWithProviders(<AddRequestPage />);
    await search();

    await userEvent.click(await screen.findByRole('button', { name: 'Choose seasons' }));

    expect(await screen.findByRole('checkbox', { name: /Season 1/ })).toBeInTheDocument();
    expect(screen.queryByRole('checkbox', { name: /Specials/ })).not.toBeInTheDocument();
  });

  it('lays the seasons out down each column, so they read in order', async () => {
    stubRoutes({
      results: [seriesResult],
      seasons: seasons(
        { season_number: 1 },
        { season_number: 2 },
        { season_number: 3 },
        { season_number: 4 },
        { season_number: 5 },
      ),
    });

    renderWithProviders(<AddRequestPage />);
    await search();

    await userEvent.click(await screen.findByRole('button', { name: 'Choose seasons' }));

    const first = await screen.findByRole('checkbox', { name: /Season 1/ });
    // Three columns of two rows, filled downwards: 1-2, 3-4, 5.
    const grid = first.closest('[style*="grid-auto-flow"]');
    expect(grid).toHaveStyle({ gridAutoFlow: 'column', gridTemplateRows: 'repeat(2, auto)' });
  });

  it('asks a movie for nothing but the folder', async () => {
    stubRoutes({ results: [movieResult] });

    renderWithProviders(<AddRequestPage />);
    await search('arrival');

    await userEvent.click(await screen.findByRole('button', { name: 'Request' }));

    expect(screen.queryByText('Seasons')).not.toBeInTheDocument();
    await userEvent.click(await screen.findByRole('button', { name: 'Add request' }));

    await waitFor(() =>
      expect(apiRequest).toHaveBeenCalledWith('/discover/requests', {
        method: 'POST',
        body: {
          type: 'movie',
          provider_id: 329865,
          root_folder_path: '/media/movies',
          season_numbers: undefined,
          monitor_new_seasons: false,
        },
      }),
    );
  });

  it('hides the folder picker for media the *arr app already holds', async () => {
    stubRoutes({
      results: [knownSeries],
      inLibrary: true,
      seasons: seasons({ season_number: 1 }),
    });

    renderWithProviders(<AddRequestPage />);
    await search();

    await userEvent.click(await screen.findByRole('button', { name: 'Choose seasons' }));

    expect(await screen.findByText(/already in Sonarr/i)).toBeInTheDocument();
    expect(screen.queryByRole('textbox', { name: 'Library folder' })).not.toBeInTheDocument();
  });

  it('reports a failed search without losing the term', async () => {
    stubRoutes({ searchError: new Error('TVDB is unreachable') });

    renderWithProviders(<AddRequestPage />);
    await search();

    expect(await screen.findByText('Search failed')).toBeInTheDocument();
    expect(screen.getByText('TVDB is unreachable')).toBeInTheDocument();
    expect(screen.getByRole('searchbox')).toHaveValue('thrones');
  });

  it('shows an empty state when the provider has no match', async () => {
    stubRoutes({ results: [] });

    renderWithProviders(<AddRequestPage />);
    await search('nothing at all');

    expect(await screen.findByText('No matches found')).toBeInTheDocument();
  });

  it('prompts for a search before anything has been typed', () => {
    stubRoutes({});

    renderWithProviders(<AddRequestPage />);

    expect(screen.getByText('Search for something to request')).toBeInTheDocument();
    expect(apiRequest).not.toHaveBeenCalled();
  });
});
