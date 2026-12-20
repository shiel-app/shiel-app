# Contributing to Shiel

Issues and pull requests are welcome.

## Conventions

- Dependency-light: Python standard library first, plain HTML, CSS and JavaScript, no build step, no front-end framework.
- Cross-platform: macOS, Linux and (experimentally) Windows. Put OS differences in `hostos.py`.
- No native dialogs: never `alert()`, `confirm()` or `prompt()`. Use `Dialog.confirm` / `Dialog.prompt` in `static/dialog.js`.
- Touch first: act on `click`, never on `pointerdown` or `touchstart`. Touch targets are at least 40px, and text fields at least 16px on touch.
- Tooltips (`data-tooltip`) go only on icon-only buttons, in one to three words.
- Use the tokens in `static/shiel.css`; add no new colors or sizes.
- Add tests for server changes. A test that imports app code must `import hermetic` before any app module.

## Running tests

```bash
venv/bin/python -m unittest discover tests -v
```

## What a clone contains

Some project files are kept out of the public repository, including parts of the test suite, the design notes and
agent instructions. CI runs the tests that are in the repository; maintainers run additional checks locally before
merging, so a maintainer may ask for changes your CI run did not flag.

## Security

Report vulnerabilities privately through
[GitHub's security advisories](https://github.com/shiel-app/shiel-app/security/advisories/new), not in a public issue.
