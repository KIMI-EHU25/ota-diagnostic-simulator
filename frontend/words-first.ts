import type { Plugin } from 'vite';

/**
 * On a slow connection the page is white until its style sheet and its program have come,
 * because a style sheet in the head holds back everything.  So the first words stand in the
 * HTML file itself, and the style sheet comes after them.  The program waits for the style
 * sheet as before and then takes the place of these words.  They appear only after a second,
 * so that nothing flickers on a usual connection.  A build with several HTML files names the
 * words of each.
 */
const STYLE = `<style>
      html { background: #0d1214; color: #e9eeee; }
      .first-words { margin: 24px; font: 16px/1.5 system-ui, sans-serif; animation: first-words 0s 1s both; }
      @keyframes first-words { from { visibility: hidden; } }
    </style>`;

export function wordsFirst(words: string | Readonly<Record<string, string>>): Plugin {
  return {
    name: 'words-first',
    transformIndexHtml: {
      order: 'post',
      handler(html, { filename }) {
        const said = typeof words === 'string' ? words : words[filename.split('/').at(-1)!];
        const sheets = html.match(/<link rel="stylesheet"[^>]*>/g) ?? [];
        return sheets
          .reduce((rest, sheet) => rest.replace(sheet, ''), html)
          .replace('</head>', `  ${STYLE}\n  </head>`)
          .replace(
            '<div id="root"></div>',
            `<div id="root"><p class="first-words" role="status">${said}</p></div>\n    ${sheets.join('\n    ')}`,
          );
      },
    },
  };
}
