import { Badge, Button, Group, NumberInput, Paper, Select, Stack, Text } from '@mantine/core';
import { useTranslation } from 'react-i18next';

import type { MappingDraft } from '@/features/releases/fileMapping/useFileMappingForm';
import { useIsMobile } from '@/hooks/useIsMobile';
import type { MediaRequest, ReleaseFile } from '@/types';
import { formatEpisodeCode, isVideoFile, withoutRootFolder } from '@/utils/files';
import { formatFileSize } from '@/utils/formatters';

const optionLabel = (request: MediaRequest) => `${request.title} (${request.year})`;

interface FileMappingRowProps {
  file: ReleaseFile;
  /** The folder the whole release sits in, which no row needs to repeat. */
  rootFolder: string | null;
  draft: MappingDraft;
  requests: MediaRequest[];
  requestsDisabled: boolean;
  isDirty: boolean;
  onSelectRequest: (request: MediaRequest | null) => void;
  onChange: (changes: Partial<MappingDraft>) => void;
  onIgnoredChange: (ignored: boolean) => void;
}

export function FileMappingRow({
  file,
  rootFolder,
  draft,
  requests,
  requestsDisabled,
  isDirty,
  onSelectRequest,
  onChange,
  onIgnoredChange,
}: FileMappingRowProps) {
  const { t } = useTranslation();
  const isMobile = useIsMobile();
  const stored = file.request_mapping;
  const isSeries = draft.mappingType === 'series';
  const ignored = Boolean(draft.ignored);

  const options = requests.map((request) => ({
    value: request.id,
    label: optionLabel(request),
  }));

  const selected = requests.find((request) => request.id === draft.requestId);

  // The request needs the whole row on a phone; the episode fields go below it.
  const selectFlex = isMobile ? '1 1 100%' : '1 1 260px';
  const episodeFieldsFlex = isMobile ? '1 1 100%' : '1 1 200px';

  return (
    <Paper
      withBorder
      radius="md"
      p="md"
      bg={draft.requestId ? 'rgba(59, 130, 246, 0.08)' : undefined}
    >
      <Stack gap="sm">
        <Stack gap={6}>
          {/*
            Shown in full, never clamped: the episode number that distinguishes
            one file from the next sits at the end of these names, so cutting the
            tail off is what makes a row impossible to map with confidence.
          */}
          <Group gap="xs" wrap="nowrap" align="flex-start">
            <Text>{isVideoFile(file.name) ? '🎬' : '📄'}</Text>
            <Text fw={600} className="break-anywhere" style={{ minWidth: 0 }}>
              {withoutRootFolder(file.name, rootFolder)}
            </Text>
          </Group>

          <Group gap="xs" wrap="wrap">
            <Text size="xs" c="dimmed">
              {formatFileSize(file.size)}
            </Text>
            {/*
              About what this row would save, not about what the server holds:
              a row automapping could not place has to stop reading as mapped.
            */}
            {draft.requestId && (
              <Badge size="sm" variant="light" color="blue">
                {t('fileMapping.mapped', { defaultValue: 'Mapped' })}
              </Badge>
            )}
            {ignored && (
              <Badge size="sm" variant="light" color="gray">
                {t('fileMapping.ignored', { defaultValue: 'Ignored' })}
              </Badge>
            )}
            {isDirty && (
              <Badge size="sm" variant="light" color="yellow">
                {t('fileMapping.changed', { defaultValue: 'Changed' })}
              </Badge>
            )}
            <Button
              size="compact-xs"
              variant="subtle"
              color="gray"
              ml="auto"
              onClick={() => onIgnoredChange(!ignored)}
            >
              {ignored
                ? t('fileMapping.unignore', { defaultValue: 'Stop ignoring' })
                : t('fileMapping.ignore', { defaultValue: 'Ignore' })}
            </Button>
          </Group>
        </Stack>

        {/*
          Only while the two disagree: otherwise it repeats the select above, and
          a cleared row would still be told what it is mapped to.
        */}
        {stored && isDirty && (
          <Text size="sm" c="dimmed" className="break-anywhere">
            {t('fileMapping.current', { defaultValue: 'Current' })}:{' '}
            {stored.request_title || stored.request_id}
            {stored.mapping_type === 'series' &&
              ` — ${formatEpisodeCode(stored.season, stored.episode)}`}
          </Text>
        )}

        {ignored ? (
          <Text size="sm" c="dimmed">
            {t('fileMapping.ignoredHint', {
              defaultValue: 'Automatic mapping will leave this file alone.',
            })}
          </Text>
        ) : (
          <Group align="flex-start" wrap="wrap" gap="sm">
            <Stack gap={4} style={{ flex: selectFlex, minWidth: 0 }}>
              <Select
                label={t('fileMapping.request', { defaultValue: 'Request' })}
                placeholder={t('fileMapping.selectRequest', {
                  defaultValue: 'Select a request...',
                })}
                data={options}
                value={draft.requestId || null}
                disabled={requestsDisabled}
                searchable
                clearable
                onChange={(value) =>
                  onSelectRequest(requests.find((request) => request.id === value) ?? null)
                }
              />
              {/*
              A select renders a single-line input, so a long series title is cut
              off no matter how wide the field is. Repeat it underneath where it
              can wrap, so the chosen request is always legible.
            */}
              {selected && (
                <Text size="xs" c="dimmed" className="break-anywhere">
                  {optionLabel(selected)}
                </Text>
              )}
            </Stack>

            {isSeries && (
              <Group gap="sm" wrap="nowrap" style={{ flex: episodeFieldsFlex, minWidth: 0 }}>
                <NumberInput
                  label={t('fileMapping.season', { defaultValue: 'Season' })}
                  min={0}
                  inputMode="numeric"
                  style={{ flex: 1, minWidth: 0 }}
                  value={draft.season ?? ''}
                  onChange={(value) =>
                    onChange({ season: typeof value === 'number' ? value : undefined })
                  }
                />
                <NumberInput
                  label={t('fileMapping.episode', { defaultValue: 'Episode' })}
                  min={1}
                  inputMode="numeric"
                  style={{ flex: 1, minWidth: 0 }}
                  value={draft.episode ?? ''}
                  onChange={(value) =>
                    onChange({ episode: typeof value === 'number' ? value : undefined })
                  }
                />
              </Group>
            )}

            {isSeries && draft.season === 0 && (
              <Text size="xs" c="dimmed" style={{ flex: '1 1 100%' }}>
                {t('fileMapping.specialHint', {
                  defaultValue: 'Season 0 is specials: Sonarr files this with the series specials.',
                })}
              </Text>
            )}
          </Group>
        )}
      </Stack>
    </Paper>
  );
}
