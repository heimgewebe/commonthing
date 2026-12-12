import type { Handle } from "@sveltejs/kit";

// The static adapter also renders the client-only shell. Give it a fallback
// without appending a second title to pages with prerendered content.
export const handle: Handle = ({ event, resolve }) =>
  resolve(event, {
    transformPageChunk: ({ html }) =>
      html.includes("<title")
        ? html
        : html.replace(
            "</head>",
            "<title>commonThing – Commons gemeinsam verwalten</title></head>",
          ),
  });
