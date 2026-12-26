---
name: adapt-existing-document
description: Adapt an existing LaTeX document to the conventions the figure tooling needs (Sections/[Name]/Figures, \graphicspath, bare filenames, labels mirroring filenames), one section at a time — in place, or moved from .setup/[document]/import-source/ into the template. Use after add-document in adapt or import mode, or when generated figures aren't found by the document.
---

# Adapt an existing document

**First, invoke `/project-workspace:setup-observer`** (once per session): it records where this guide and
reality disagree, so the maintainer can fix the guide.

Find the document: `uv run --no-project --python 3.12 "${CLAUDE_SKILL_DIR}/../setup-project-workspace/setup_workspace.py" --root "${CLAUDE_PROJECT_DIR}" document`
prints it as JSON — the one this session is inside, else the only one; with several it lists
them: ask, then pass `--document <name>`. Below, `<writing_dir>` is its `path`,
`<analysis_dir>` its `analysis_path`, and the mode is `import` if
`.setup/<dir>/import-source/` exists at the workspace root, else `adapt`. **No analysis
repo** (`analysis_path` null): skip every step that runs one (the generated-figure proof,
deleting the example notebook, `check-figure-parity`) — a section is proved when the
document compiles. `DOC_MAIN_TEX` then goes in `<writing_dir>/.env` (gitignored there),
else in `<analysis_dir>/.env`.
Then read `<writing_dir>/AGENTS.md` and the template's
[SETUP.md](https://github.com/c-energie/writing-template/blob/main/SETUP.md) section
"Adapting an existing document" — that is the authority; this skill is the procedure.

Rules:
- **One section at a time.** Move one, prove a figure lands, commit, then the next.
- **Never rename a committed figure file**, and never change prose. Layout and markup only.
- **Ask before every commit and push.** In `adapt` mode the repo is live on Overleaf: a
  push followed by "Pull GitHub changes into Overleaf" is what makes a change real there.
- You cannot see a rendered PDF. What you can check: balanced braces, every
  `\subfile`/`\input`/`\include`/`\includegraphics`/`\ref` target exists. If `check` showed
  `[ok] latexmk`, build locally: `make` only if the repo has a `Makefile` and `check` showed
  `[ok] make`, otherwise `latexmk -pdf -interaction=nonstopmode -halt-on-error <root>.tex` with
  the root `.tex` (an adopted Overleaf repo has no Makefile, and `make` is optional — #89).
  The build leaves aux files (`.aux`, `.log`, `.fls`, `.fdb_latexmk`, the PDF) in a repo that
  syncs to Overleaf: build in a scratch copy, or keep them out of every commit. With no
  latexmk, ask the user to recompile on Overleaf after each section and report errors back.

## What is required, and what is not

| Required | Why it matters |
|---|---|
| A root `.tex` at the repo root | Everything starts there. `main.tex`, `thesis.tex`, `dissertation.tex`, `report.tex`, `book.tex` are found automatically; any other name → set `DOC_MAIN_TEX=<name>.tex` in `<analysis_dir>/.env`. **Do not rename it.** |
| Figures referenced by **bare filename** (`\includegraphics{foo.png}`, never `figs/ch2/foo.png`) | `\graphicspath` resolves them; the tooling indexes by name |
| Labels mirroring filenames (`foo.png` ↔ `\label{Fig: foo}`) | How the analysis tooling knows a figure is already placed; without it, re-running a notebook appends a duplicate block |
| Sections that get generated figures live in `Sections/<Name>/` with a `Figures/` dir | Where `doc_analysis` writes |
| Figure filenames unique across the whole document | Two matches = `ambiguous`, silently dropped from wiki/site |

Not required — leave alone: the document class, the root filename, the `.sty` name, the
bibliography location, whether a glossary exists, `\chapter` vs `\section`.

## Mode `adapt` — restructure in place

1. **Survey.** List the root `.tex`, how sections are pulled in (`\subfile`/`\input`/`\include`),
   where figures live, every `\graphicspath` (and which file it is in), every
   `\includegraphics` that uses a path or extension, whether the preamble already
   defines `\width` and loads `float` (step 3 needs both), and whether the body is
   two-column — a `twocolumn` class option, a `\twocolumn` command, a `multicols`
   environment, or a journal/conference class that is two-column by default (step 3's
   `\width` must then fit a column, not the page). Report it as a table and agree
   with the user which section to do first — pick one that will get generated figures soonest.
2. **Move one section.**
   ```bash
   mkdir -p Sections/<Name>/Figures
   git mv <old>/<file>.tex Sections/<Name>/
   git mv <old figure files for this section> Sections/<Name>/Figures/
   ```
   `git mv` (not copy) keeps history and lets Overleaf's sync see a move.
3. **Fix the references.** The `\input`/`\subfile` line in the root `.tex`; add
   `Sections/<Name>/Figures/` to `\graphicspath` (it does **not** recurse — one entry per
   directory, each with a trailing slash, each in its own braces); make that section's
   `\includegraphics` bare filenames. If a section used `\subfile`, the `subfiles` package
   must already be loaded; don't introduce it if they use `\input`.

   **`\graphicspath` is declared once, in a root-level `.sty` or the root `.tex`** — never in
   an `\input`/`\include`/`\subfile`-d file. LaTeX does not care, but doc-publish reads it
   only from the repo root's `.sty` files and the root `.tex`, and the first declaration it
   finds wins: one left in an `\input`-ed `setup.tex` is invisible to it, and a second one
   elsewhere is silently ignored. (Its last-resort search of `Sections/` can make a figure
   resolve anyway, so a misplaced `\graphicspath` does not show up as an error.) If the
   survey found it in a nested file, move the whole declaration to the root `.tex`'s
   preamble, or to a root `.sty` the document already `\usepackage`s, and add new entries
   there.

   **The preamble must define `\width` and load `float`.** The blocks `save_fig` appends use
   `\begin{figure}[H]` (needs `float`) and `width=\width`; the template defines `\width`
   in its `document_settings.sty`, which an adapted document does not have. Add, beside
   `\graphicspath`:
   ```latex
   \usepackage{float}
   \providecommand{\width}{0.95\linewidth}
   ```
   `\linewidth`, not `\textwidth`: in single-column text the two are equal, but in a
   two-column body (`twocolumn`, `multicols`, most journal and conference classes — the
   common case for an adopted paper) `\textwidth` is the whole page, so a
   `0.95\textwidth` figure is nearly twice its column and overflows it (#90). `\linewidth`
   is the width of the column the figure sits in, so the one default fits both; if the
   survey found a two-column body, this is what keeps it inside its column.
   `\providecommand` leaves an existing `\width` alone — if the survey found the class or
   preamble already defines one, check with the user that it is a width (a length or a
   `\linewidth` fraction — one written against `\textwidth` overflows a two-column body
   the same way), because every generated figure will be sized by it.
4. **Labels.** For figures this section's notebooks will (re)generate, the label must be
   `Fig: <stem>`. Renaming a label means updating every `\ref`/`\cref` to it — grep the
   whole repo. Leave figures nobody will regenerate alone.
5. **Prove it.** Recompile (the local build from Rules, or Overleaf). Then, from the analysis repo,
   `uv run notebook-skeleton new <Name> <notebook>` and fill in its figure cell to save one
   figure for this section. (If `/project-workspace:adapt-existing-analysis` will bring this section's real
   notebooks in later, delete this one then.) Confirm the PNG landed in
   `Sections/<Name>/Figures/` and a commented `\begin{figure}` block was appended. Then
   **uncomment that block once and recompile**: it is the only check that `\width`, `float`
   and the `\graphicspath` entry from step 3 work, because the block compiles nowhere while
   it is commented. Re-comment it afterwards if the figure is not meant to appear yet.
   **After the first section only** (with an analysis repo), finish the proof that
   `add-analysis` §4 deferred — it could not run while the document had no `Sections/` (#3).
   From `<analysis_dir>/`:
   `uv run python -c "import sys; from doc_analysis import notebook_setup, document_repo; notebook_setup(); print(sys.executable); print(document_repo())"`.
   Expect the analysis repo's `.venv` interpreter, then the absolute path of the document
   repo. Anything else is a deviation to log with `/project-workspace:setup-observer`.
6. **Commit** in the document repo (ask), push, then Overleaf → Pull GitHub changes.
7. Repeat for the next section. Sections that will never hold generated figures may stay
   where they are.

## Mode `import` — move into the template layout

The new document repo is the initialised template; the old document is in
`.setup/<dir>/import-source/` at the workspace root (read-only reference — never edit it,
never commit it).

**If the source was a document file** (Word, ODT, Markdown, …), setup converted it with
pandoc: `.setup/<dir>/import-source/` holds one `<name>.tex` and a `media/` folder, and its
captions have already lost any `Figure 3:` / `Table 1.` prefix. Nothing else was fixed.
Work through this list as each section moves in (step 4):

- **Headings.** A Word heading can come through as `\paragraph{...}` holding a whole
  paragraph, or with a long auto-generated `\label`. Restructure them into proper
  `\section`/`\subsection` headings with short labels.
- **Equations.** Remove blank lines inside `equation` environments: LaTeX rejects them.
- **Images against captions.** View each image and confirm it matches its caption.
  Captions on images placed inline in Word can be paired off by one.
- **`\textbackslash` in the text** means LaTeX was typed inside Word and pandoc escaped it
  (`\textbackslash citep\{X\}`). Fix those spots by hand, back to the LaTeX intended.
- **Images into place.** pandoc names them `media/media/image1.png` and so on. Move each
  into `Sections/<Name>/Figures/` under a descriptive, document-wide unique name, and
  follow the bare-filename, label and `\graphicspath` rules above.

1. **Class and preamble.** Copy any `.cls` beside `main.tex` and swap the `\documentclass`
   line. Move the old preamble's packages and macros into `document_settings.sty`, keeping
   what the template already loads and resolving duplicate/conflicting packages with the
   user. Old acronym/glossary entries → `glossary_terms.tex`.
2. **Front matter** into `Preamble/` (title page, abstract, acknowledgements).
3. **Bibliography** `.bib` files into `Bibliographies/`; fix `\addbibresource`. If the old
   document used BibTeX (`\bibliography{}`) rather than biblatex, ask before converting.
4. **Sections**, one at a time, each into `Sections/<Name>/<file>.tex` with its figures in
   `Sections/<Name>/Figures/`, a `\subfile` line in `main.tex` in reading order, and a
   `\graphicspath` line in `document_settings.sty`. Each section file needs the
   `\documentclass[../../main.tex]{subfiles}` wrapper — copy it from
   `Sections/Example/example.tex`. Apply the bare-filename and label rules above as you go.
5. Once the first real section compiles and a generated figure lands in it, remove the
   example — all of it, because every leftover is still indexed by name somewhere.
   1. **In the document repo, delete `Sections/Example/`**, its `\subfile` line and its
      `\graphicspath` entry. A plain `git rm -r` refuses: the setup proof run rewrote
      `tables.tex`, so the tracked files carry local modifications. And `git rm` only
      touches tracked files, leaving the generated `Figures/example_scatter.png` behind —
      a figure still found under `Sections/` by name. So force the removal, then delete
      the directory:
      ```bash
      git rm -rf Sections/Example; rm -rf Sections/Example
      ```
      ```powershell
      git rm -rf Sections/Example; Remove-Item -Recurse -Force Sections/Example -ErrorAction SilentlyContinue
      ```
      The second command runs regardless, so a re-run after a partial removal still clears
      the untracked files. `Sections/Example` must no longer exist afterwards.
   2. **In the analysis repo, delete the example notebook** (`notebooks/example/`) and its
      `figures_config.toml` entry.
   3. **Remove what the example wrote outside its section: `figures_html/` in the analysis
      repo and `figures_manifest.json` at the document root.** `figures_html/` is gitignored,
      so nothing above touches it, and the manifest is not under `Sections/`, so 5.1 misses
      it; `check-figure-parity --snapshot` reads both. Left in place, the snapshot records
      `example_scatter` at its old `Sections/Example/Figures/` path as if it were part of the
      document. Since analysis-template ADR-0003 the manifest lives in the document, not in
      `figures_html/` (#91). In the analysis repo, delete `figures_html/example_scatter.html`.
      Then open `<document>/figures_manifest.json` (`..` from a nested analysis repo) and
      delete the `example_scatter` entry (label `Fig: example_scatter`), keeping the JSON
      valid. The manifest is tracked, so this edit is part of step 7's document-repo commit.
      From the analysis repo, check nothing is left in either place:
      ```bash
      grep -rl example_scatter figures_html <document>/figures_manifest.json   # must print nothing
      ```
      ```powershell
      Get-ChildItem -Recurse -File figures_html, <document>/figures_manifest.json | Select-String -List -Pattern example_scatter   # must print nothing
      ```
      A `No such file` / `Cannot find path` error naming the manifest means `save_fig` has not
      yet written it to the document: the first real section's figure (step 5's precondition)
      should have, so find out why before going on.
   4. **Re-run `uv run check-figure-parity --snapshot`** from the analysis dir, then confirm
      the new baseline holds no example path:
      ```bash
      grep -E 'Sections/Example/|example_scatter' docs/figure_png_baseline.json   # must print nothing
      ```
      ```powershell
      Select-String -Pattern 'Sections/Example/|example_scatter' -Path docs/figure_png_baseline.json   # must print nothing
      ```
      If it still lists one, something in step 5.3 survived: find it rather than editing
      the baseline by hand.

   No analysis repo: do 5.1 only.
6. Diff the old and new document for lost content: every `\label` in the old should exist
   in the new. Report any that don't.
7. Commit (ask), push, then Overleaf **New Project → Import from GitHub**. Delete
   `.setup/<dir>/import-source/` at the workspace root.

## Finish

Update `<writing_dir>/AGENTS.md` so its layout description matches the document as it now
is (it was written for the template's example layout). Then suggest `/project-workspace:setup-doc-publish`
if they want a corpus/wiki/site — its `doc-publish build` is the strictest audit of
everything above and will name anything still unresolved.
