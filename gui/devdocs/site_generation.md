# Static site generation

Follow [Building the website](../../docs/site_generation.md) from the repository
root. With the dependencies installed, `make site` from `gui/` builds the same
site. Public app guides still live at `app/docs/` and developer docs at
`app/devdocs/`.

Edit Learn lessons in `gui/next/src/routes/learn/` and their translations in
`gui/resources/BuiltinStrings/`. The website runs `gui/next/scripts/build-learn-site.mjs`
to render the lessons and glossary as HTML. Diagrams and glossary search use
local scripts. `site-links.ts` maps links to the matching guide, or shows the
name of the task in the desktop app when it has no website equivalent.
