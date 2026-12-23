/** overseer design tokens — terminal-heritage console theme.
 * Source CSS lives in src/web/static/css (assets.css imports the partials).
 * Rebuild after editing templates, scripts or styles:  npm run css
 */
// Colour values live in css/base.css as CSS variables, so a palette can change
// while a page is open; here each only gets its utility names.
const token = name => `rgb(var(--color-${name}) / <alpha-value>)`;

module.exports = {
  content: [
    "./src/web/templates/**/*.html",
    "./src/web/static/js/**/*.js",
  ],
  theme: {
    // A compact desktop scale, not a tiny one. Labels stay dense at 12px;
    // every reading size clears the 14px floor.
    fontSize: {
      label: ['12px', '1.45'],
      data:  ['14px', '1.5'],
      title: ['24px', '1.2'],
      hero:  ['28px', '1.1'],
    },
    extend: {
      colors: Object.fromEntries([
        "ink", "panel", "panel2", "line-soft", "line", "line-strong",
        "phosphor", "warn", "gain", "loss", "long", "short", "body", "dim", "faint",
      ].map(name => [name, token(name)])),
      // Mono carries the terminal voice: data, labels, controls, navigation
      // and system status messages. Sans is reserved for page titles and prose.
      // Both families are self-hosted (css/fonts.css).
      fontFamily: {
        mono: ['"IBM Plex Mono"', 'ui-monospace', 'SFMono-Regular', 'Menlo',
               'Consolas', '"Liberation Mono"', 'monospace'],
        sans: ['"IBM Plex Sans"', 'ui-sans-serif', 'system-ui', '-apple-system',
               'BlinkMacSystemFont', '"Segoe UI"', 'sans-serif'],
      },
      borderRadius: { DEFAULT: "4px", md: "8px" },
      letterSpacing: { label: "0.1em" },
      boxShadow: {
        popover: "0 12px 32px -8px rgb(0 0 0 / 0.6)",
      },
    },
  },
  plugins: [],
};
