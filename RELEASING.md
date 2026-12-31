# Releasing prtrail

prtrail is not on PyPI yet. The name `prtrail` was free on PyPI and TestPyPI when last checked
(Dec 28 2026: `https://pypi.org/pypi/prtrail/json` and `https://test.pypi.org/pypi/prtrail/json` both
return 404). It is not reserved: whoever uploads first gets it, and an upload to TestPyPI does not reserve
it on PyPI.

The order of a release: tests pass on Linux, macOS and Windows, the tag is pushed, the desktop apps are
built from the tag and attached to a draft GitHub release, and only then is the release published, which
is what uploads to PyPI. PyPI is last because a version can be uploaded only once and its README is frozen
on the PyPI page for good.

## 0. Before any release

1. In one PR, bump the version in one place, `src/prtrail/__init__.py` (`__version__ = "X.Y.Z"`;
   `pyproject.toml` reads it from there), and check that README.md is right for that version: the install
   lines, "What has been tested for real", and the video links (see "Videos" below). Let CI pass on all
   three systems, then merge.
2. Run the checks from a clean checkout of `main`:

   ```bash
   git checkout main && git pull
   python3 -m pip install -e ".[dev]" && python3 -m pytest -q
   (cd frontend && npm ci && npm run build) && git status --porcelain src/prtrail/web   # must print nothing
   ```

## 1. Build locally and smoke test

```bash
cd ~/prtrail
rm -rf dist && python3 -m pip install --upgrade build twine
python3 .github/scripts/pypi_readme.py vX.Y.Z    # README links point at GitHub for the PyPI page
python3 -m build                                 # dist/prtrail-X.Y.Z.tar.gz and dist/prtrail-X.Y.Z-py3-none-any.whl
git checkout README.md                           # undo the rewrite; never commit it
python3 -m twine check dist/*

python3 -m venv /tmp/prtrail-wheel && /tmp/prtrail-wheel/bin/pip install dist/*.whl
/tmp/prtrail-wheel/bin/prtrail --version
/tmp/prtrail-wheel/bin/prtrail doctor
/tmp/prtrail-wheel/bin/prtrail demo --instant     # Ctrl+C to stop
```

The wheel is about 1 MB: the Python code, the built UI, the demo fixtures and the rule packs. The demo
video and screenshots stay in git only. With uv instead of build and twine: `uv build`, then `uvx twine check dist/*`.

## 2. TestPyPI first

1. Make an account on https://test.pypi.org (separate from PyPI), turn on two-factor sign-in, and create
   an API token scoped to "Entire account" (a first upload cannot use a project-scoped token).
2. Upload and try it:

   ```bash
   python3 -m twine upload --repository testpypi dist/*      # user: __token__, password: the TestPyPI token
   python3 -m venv /tmp/prtrail-test && /tmp/prtrail-test/bin/pip install \
     --index-url https://test.pypi.org/simple/ --extra-index-url https://pypi.org/simple/ prtrail==X.Y.Z
   /tmp/prtrail-test/bin/prtrail --version && /tmp/prtrail-test/bin/prtrail demo --instant
   ```

   The extra index is needed because the dependencies (fastapi, anthropic, tree-sitter and so on) are on
   PyPI, not TestPyPI. Check the project page at https://test.pypi.org/project/prtrail/ renders the README
   with its screenshots.

## 3. PyPI with a trusted publisher (recommended)

Trusted publishing lets the GitHub workflow upload with a short-lived OpenID Connect token, so no PyPI
token is stored anywhere. `.github/workflows/release.yml` is already in the repo and does nothing until
the three switches below are on.

One-time setup:

1. On https://pypi.org, make an account with two-factor sign-in, then go to Your account, Publishing,
   "Add a new pending publisher" (this works before the project exists):
   * PyPI project name: `prtrail`
   * Owner: `anupam8nith`
   * Repository name: `prtrail`
   * Workflow name: `release.yml`
   * Environment name: `pypi`
2. In the GitHub repo: Settings, Environments, New environment, name it `pypi`. Optionally add yourself
   as a required reviewer so every upload waits for your click.
3. In the GitHub repo: Settings, Secrets and variables, Actions, Variables, New repository variable:
   `PYPI_PUBLISH` = `true`. Until this variable is set, the release workflow skips every job.

Each release:

```bash
# 1. Tag the merged commit. Nothing is published yet.
git tag -a vX.Y.Z -m "prtrail X.Y.Z" && git push origin vX.Y.Z

# 2. Build both desktop apps from the tag (about 20 minutes) and fetch them.
gh workflow run "Desktop apps" --ref vX.Y.Z -f build=all
gh run watch "$(gh run list --workflow "Desktop apps" --limit 1 --json databaseId -q '.[0].databaseId')"
rm -rf desktop-dl && gh run download --dir desktop-dl -n prtrail-macos -n prtrail-windows
cat desktop-dl/*/SHA256SUMS-*.txt > desktop-dl/SHA256SUMS && cat desktop-dl/SHA256SUMS

# 3. A draft release with the apps attached. A draft never uploads to PyPI.
gh release create vX.Y.Z --draft --title "prtrail X.Y.Z" --generate-notes \
  desktop-dl/*/*.dmg desktop-dl/*/*-setup.exe desktop-dl/SHA256SUMS
```

Open the draft on GitHub and check that it lists `prtrail-X.Y.Z-macos-arm64.dmg`,
`prtrail-X.Y.Z-windows-x64-setup.exe` and `SHA256SUMS`, and that the checksums match what the workflow
printed. INSTALL.md and the setup video send people to these files. Then publish it:

```bash
gh release edit vX.Y.Z --draft=false
```

Publishing the release starts the workflow. It checks that the tag (without the `v`) equals
`__version__`, rewrites the README links for PyPI, builds the sdist and wheel, smoke tests the wheel in a
clean venv, and uploads with `pypa/gh-action-pypi-publish`. If the `pypi` environment has you as a
required reviewer, the upload waits for your click on the run page. If the release was published before PyPI was set up, the workflow skips
itself; once the three switches above are on, run it for that tag with
`gh workflow run "Release to PyPI" --ref vX.Y.Z` (or Actions, Release to PyPI, Run workflow, pick the tag).
It refuses any ref that is not a `v` tag. A draft release, a push or a pull
request never publishes. A version can be uploaded to PyPI only once; to fix a bad upload, yank it on PyPI
and release X.Y.Z+1.

## 3b. PyPI with a token (fallback)

If you would rather not use the workflow, do step 1 above, then create a PyPI API token (first upload:
"Entire account"; afterwards replace it with a token scoped to the `prtrail` project) and run:

```bash
python3 -m twine upload dist/*     # user: __token__, password: the PyPI token
```

Keep the token in your password manager, never in the repo or a shell profile that is committed.

## 4. After publishing

These work for anyone once version X.Y.Z is on PyPI:

```bash
pipx install prtrail          # or: python3 -m pip install prtrail
uvx prtrail demo              # runs the demo without installing, with uv (https://docs.astral.sh/uv/)
pipx upgrade prtrail          # later versions
```

Open https://pypi.org/project/prtrail/ and check that the screenshots load. They come from
raw.githubusercontent.com at the release tag, so they show only once the repo is public and the tag is pushed.

## CI

`.github/workflows/ci.yml` runs on pull requests and on pushes to `main`, cancels older runs of the same
branch, and caches pip and npm. It runs the tests on Ubuntu and macOS for Python 3.10 and 3.13 and on
Windows for 3.13, builds the wheel and smoke tests it, and fails when `npm run build` in `frontend/` does
not reproduce the committed `src/prtrail/web`. GitHub's standard runners are free for public repositories.
On a private copy, macOS minutes count ten times and Windows minutes twice against the free allowance; if
minutes run short there, drop `macos-latest` from the matrix or limit it to pushes to `main`.

## Videos

The README's "Watch:" line points at the old demo video in `docs/demo/`. When the YouTube videos are up,
replace that line with these, with the real video ids in place of DEMO_ID and SETUP_ID, and add the same
lines under the title of docs/USAGE.md. Each image is YouTube's own thumbnail and opens the video. Do this
before tagging, so the PyPI page has them.

```markdown
**Demo, 3 minutes:** a full review from start to verdict.
[![prtrail demo](https://img.youtube.com/vi/DEMO_ID/hqdefault.jpg)](https://www.youtube.com/watch?v=DEMO_ID)

**Setup, 3 minutes:** install prtrail, connect a model and run your first review.
[![prtrail setup](https://img.youtube.com/vi/SETUP_ID/hqdefault.jpg)](https://www.youtube.com/watch?v=SETUP_ID)
```
