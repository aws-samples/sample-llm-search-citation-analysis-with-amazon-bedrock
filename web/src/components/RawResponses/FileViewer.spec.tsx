import {
  describe, it, expect, vi 
} from 'vitest';
import {
  render, screen 
} from '@testing-library/react';
import type { ComponentProps } from 'react';
import { FileViewer } from './FileViewer';
import { describeViewerContract } from './ViewerHeader-fixtures';
import {
  buildContent, buildDocumentContent, buildFile
} from './FileViewer-fixtures';

/** Renders the viewer on the fixture JSON file, idle, with `overrides` applied. */
function renderFileViewer(overrides: Partial<ComponentProps<typeof FileViewer>> = {}): void {
  render(
    <FileViewer
      file={buildFile()}
      content={buildContent()}
      onDownload={vi.fn()}
      loading={false}
      {...overrides}
    />
  );
}

describe('FileViewer', () => {
  describeViewerContract({
    loadingText: /loading file/i,
    fileName: 'test-file.json',
    renderViewer: renderFileViewer,
  });

  describe('raw content display', () => {
    it('shows a download notice instead of content when the file is too large to preview', () => {
      renderFileViewer({
        content: buildContent({
          content: null,
          is_json: false,
          size: 3 * 1024 * 1024,
          too_large: true,
          max_inline_bytes: 1_000_000,
        }),
      });

      expect(screen.getByRole('status')).toHaveTextContent(
        'This file is 3.0 MB, too large to preview here (the limit is 976.6 KB). Download it to open it.'
      );
    });

    it('keeps the download button when the file is too large to preview', () => {
      const onDownload = vi.fn();
      renderFileViewer({
        onDownload,
        content: buildContent({
          content: null,
          too_large: true 
        }),
      });

      screen.getByRole('button', { name: /download/i }).click();

      expect(onDownload).toHaveBeenCalledTimes(1);
    });
    it('displays plain text for non-JSON content', () => {
      renderFileViewer({
        content: buildContent({
          is_json: false,
          content: 'plain text content',
        }),
      });

      expect(screen.getByText('plain text content')).toBeInTheDocument();
    });
  });

  describe('document content display', () => {
    it.each([
      ['provider badge', 'OpenAI'],
      ['keyword', 'test keyword'],
      ['latency', '150ms'],
    ])('displays %s for document content', (_field, text) => {
      renderFileViewer({ content: buildDocumentContent() });

      expect(screen.getByText(text)).toBeInTheDocument();
    });

    it.each([
      ['openai', 'OpenAI', 'bg-gray-100'],
      ['perplexity', 'Perplexity', 'bg-gray-100'],
      ['gemini', 'Google Gemini', 'bg-gray-100'],
      ['claude', 'Anthropic Claude', 'bg-gray-100'],
      ['meta', 'Meta', 'bg-gray-100'],
      ['mistral', 'mistral', 'bg-gray-100'],
    ])('names the %s provider badge %s and gives it the neutral %s chip, as across the dashboard', (provider, name, tint) => {
      renderFileViewer({ content: buildDocumentContent(provider) });

      expect(screen.getByText(name)).toHaveClass(tint);
    });
  });
});
