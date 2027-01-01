/*
 * Shared look for every page: fonts, colours and the few component classes
 * that would otherwise be repeated in each HTML file.
 * Load this BEFORE the Tailwind CDN script, which compiles the style tag below.
 *
 * Colour has a meaning here, so keep it that way:
 *   green  = money that is frozen (safe)
 *   red    = urgent or failed
 *   yellow = the system was unsure
 */
const THEME_CSS = `
@theme static {
  --font-sans: "Hind Siliguri", ui-sans-serif, system-ui, sans-serif;

  --color-page: #f3f5f9;
  --color-line: #d9dfe9;
  --color-ink: #16233d;
  --color-muted: #56637a;

  --color-navy: #14264a;
  --color-navy-soft: #24396a;
  --color-action: #2450a8;
  --color-action-dark: #1b3d82;
  --color-action-tint: #e8eefa;

  --color-frozen: #0f7a55;
  --color-frozen-tint: #e0f4eb;
  --color-urgent: #bf2a2a;
  --color-urgent-tint: #fdeaea;
  --color-unsure: #f7cf46;
  --color-unsure-tint: #fff6d6;
  --color-unsure-ink: #5a4300;
}

@layer base {
  body { @apply bg-page text-ink font-sans antialiased; font-variant-numeric: tabular-nums; }
  button { cursor: pointer; }
  button:disabled { cursor: not-allowed; opacity: .55; }
  a:focus-visible, button:focus-visible, summary:focus-visible {
    outline: 2px solid var(--color-action); outline-offset: 2px;
  }
  @media (prefers-reduced-motion: reduce) {
    * { animation: none !important; transition: none !important; }
  }
}

/* Bases for the button and badge classes below. Tailwind 4 can only @apply a custom class made with @utility. */
@utility btn {
  @apply inline-flex items-center justify-center rounded-md border px-3 py-1.5 text-sm font-medium whitespace-nowrap;
}
@utility badge {
  @apply inline-flex items-center rounded px-2 py-0.5 text-xs font-semibold whitespace-nowrap;
}

@layer components {
  .panel { @apply bg-white border border-line rounded-lg; }
  .panel-title { @apply text-lg font-semibold text-ink; }

  .btn-primary { @apply btn border-action bg-action text-white hover:bg-action-dark; }
  .btn-quiet { @apply btn border-line bg-white text-ink hover:bg-page; }
  .btn-danger { @apply btn border-urgent/40 bg-white text-urgent hover:bg-urgent-tint; }
  .link { @apply text-action font-medium underline-offset-2 hover:underline; }

  .field { @apply w-full rounded-md border border-line bg-white px-3 py-2 text-base text-ink focus:border-action focus:outline-2 focus:outline-action/30; }
  .field-label { @apply block text-sm font-medium text-ink mb-1; }

  .badge-urgent { @apply badge bg-urgent text-white; }
  .badge-unsure { @apply badge bg-unsure text-unsure-ink; }
  .badge-good { @apply badge bg-frozen-tint text-frozen; }
  .badge-bad { @apply badge bg-urgent-tint text-urgent; }
  .badge-plain { @apply badge bg-page text-muted border border-line; }

  .tab { @apply border-b-3 border-transparent px-1 py-3 text-base font-medium text-muted hover:text-ink whitespace-nowrap; }
  .tab-active { @apply border-action text-ink; }
  .choice { @apply px-3 py-1.5 text-sm font-medium text-muted hover:text-ink; }
  .choice-active { @apply bg-action-tint text-action-dark; }

  .data-table { @apply w-full text-left text-sm; }
  .data-table th { @apply px-4 py-2.5 font-semibold text-muted border-b border-line whitespace-nowrap; }
  .data-table td { @apply px-4 py-3 border-b border-line align-top; }
  .data-table tbody tr:last-child td { border-bottom: 0; }
  .empty { @apply px-4 py-12 text-center text-muted; }
}
`;

const FONT_BASE = "https://cdn.jsdelivr.net/npm/@fontsource/hind-siliguri@5.3.1";

function addStyle(type, css) {
  const style = document.createElement("style");
  if (type) style.type = type;
  style.textContent = css;
  document.head.append(style);
}

// Hind Siliguri covers Bangla and Latin, so caller messages match the rest of the page.
for (const weight of [400, 500, 600, 700]) {
  const link = document.createElement("link");
  link.rel = "stylesheet";
  link.href = `${FONT_BASE}/${weight}.css`;
  document.head.append(link);
}

addStyle("", "[x-cloak] { display: none !important; }");
addStyle("text/tailwindcss", THEME_CSS);
