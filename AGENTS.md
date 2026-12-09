# ftw-candidates

This repository builds Core fix candidates: a Core patch that an owner's
assistant sent through FTW Cloud's `core_fix` tool, built on the exact
release the owner's box runs and published as a public prerelease. They
are not FTW releases. Read [README.md](README.md) first; it says what a
yes means and what each job may do.

FTW Core lives in [srcfl/ftw](https://github.com/srcfl/ftw), and FTW Cloud
in srcfl/ftw-cloud. A fix that should reach every home goes to srcfl/ftw as
an ordinary pull request or issue; nothing here merges into Core.

## Rules

- The patch is untrusted code. Only the `test` job may run it, with no
  secrets, no token rights and no cache. Never let patched code run in a
  job that holds a token, writes `GITHUB_ENV` or decides what `publish`
  uploads.
- `publish` checks every file against the hashes from `fetch` and `build`.
  Keep it that way.
- Never put `${{ }}` inside a `run:` block. Pass values through `env:` and
  check each against a full-match regex first.
- Pin every action to a commit.
- `scripts/fix-candidate.py` reads patches, archives and logs as data. It
  allows a patch only by file kind and refuses the update chain, state,
  CI, scripts, modules, drivers, the contract, Energyplan workers, install
  files and licenses. Widening that list needs a review from a Core
  maintainer.
- Build and test on your own machine before you push.

## Check

```bash
python3 -m unittest discover -s scripts -p 'test_*.py'
```

## License

AGPL-3.0-only with the Energyplan permission, the same as Core.
