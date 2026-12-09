# FTW Core fix candidates

This repository builds Core fixes that an owner's assistant writes, so the
owner can try one on their own FTW box for a short window. Its releases are
**not FTW releases**. Each one is a public prerelease that one box asked
for.

FTW Core lives in [srcfl/ftw](https://github.com/srcfl/ftw). How a box runs
and ends a trial is in its
[docs/self-update.md](https://github.com/srcfl/ftw/blob/master/docs/self-update.md),
under "Fix trials".

## What happens

1. The owner's assistant sends a patch through FTW Cloud's `core_fix` tool.
   The patch names the exact release tag and commit the box runs.
2. Cloud stores the patch and starts
   [`core-fix-candidate.yml`](.github/workflows/core-fix-candidate.yml) here
   with the fix id.
3. The workflow fetches the patch from Cloud, checks it, applies it to that
   srcfl/ftw tag, builds Core for arm64 and amd64, runs Core's tests and
   publishes a prerelease named `vX.Y.Z[-beta.N]-fix.<id>`.
4. It reports the outcome to Cloud. The assistant shows it to the owner.
5. After the owner says yes in chat, the box downloads the archive from
   this repository's releases, checks its SHA-256 and runs it as a trial
   through its update chain. It goes back to the release at the end of the
   window (60 minutes at most), when the fix crashes, and on reboot.

## Read this before you say yes

- A trial runs with Core's full rights on the box. It can drive the
  battery, the charger and every other device Core controls.
- A hostile patch can turn off its own revert or keep itself. The fallback
  lives in code the patch may not change, but the running fix can still
  write to the disk it runs from.
- The assistant sets the "owner said yes" flag. The box cannot tell the
  owner's yes from one injected into the assistant's chat.
- The patch, the build logs and the archives are public here, and they
  stay public.
- When a trial ends without keep, the box puts back `config.yaml` and the
  settings document, and nothing else. Anything else the fix changed
  stays: history, access grants, tokens, files and drafts. A revert removes
  nothing a hostile patch planted.
- The box trusts FTW Cloud for the fix's tag and SHA-256. It trusts anyone
  who can write releases or tags in this repository, or who holds its
  Cloud token, to supply the build.
- The test results, the log tail and the error in the report come from the
  job that ran the patched code. They can say anything, so a pass proves
  nothing about safety.

## The jobs

The patch is untrusted code. The workflow splits the work so that no job
that runs patched code makes, or vouches for, what the box runs.

| Job | Trust | Does |
|---|---|---|
| `fetch` | trusted | Reads the fix from Cloud, checks the patch and its base, hashes `fix.patch` and `fix.json`, reads the base release's archive sizes. Sees the Cloud token. |
| `build` | trusted | Applies the patch and runs `go build` with cgo off. It runs no test, no generator and no make target from the patched tree. Packages with the unpatched base's script and hashes every archive. |
| `test` | **untrusted** | Runs `go vet`, Go tests and web tests with the patch. No secrets, no token rights. Publish waits for it to pass but uses nothing it uploads. A pass shows quality, not safety: the patch's own code runs here and can fake one. |
| `publish` | trusted | Checks the archives against the build job's hashes, reads them as data and creates the prerelease. Takes tag, base and file list only from `fetch`. |
| `report` | trusted | Posts the outcome to Cloud. Reads the test job's summary only as bounded data. Sees the Cloud token. |

No job uses a cache. Actions are pinned to commits.

## What a patch may change

[`scripts/fix-candidate.py`](scripts/fix-candidate.py) lets a patch touch
only files ending in `.go`, `.js`, `.mjs`, `.html`, `.css`, `.md`, `.json`,
`.yaml`, `.yml`, `.txt` or `.svg`. It refuses every other file, such as cgo
and assembly sources (`.c`, `.h`, `.s`), SWIG files, shell scripts and
binaries, and a deleted or renamed file counts too. Among the allowed
files, it refuses a patch that touches:

- workflows, build and install scripts: `.github/`, `scripts/`, any
  `Makefile`, `makefile` or `GNUmakefile`, `install.sh`, `deploy/`;
- the update chain: `go/cmd/ftw-launcher/`, `go/internal/nativeupdate/`,
  `go/internal/selfupdate/`, `go/cmd/ftw/native_update.go`,
  `go/cmd/ftw/fix_settings.go`;
- stored data: `go/internal/state/`, `state-schema.json`;
- dependencies and the toolchain: any `go.mod`, `go.sum`, `go.work`,
  `go.work.sum`, `package.json`, `package-lock.json`, `go/vendor/`, any
  `vendor/` under `go/`, `web/vendor/`, and any `toolchain` line;
- git's own behaviour: `.gitattributes`, `.gitmodules`;
- pinned or shared files: `drivers/`, `contract/`, `optimizer/native/`;
- license files.

It also refuses binary changes, links, submodules, file modes other than
644 and 755, quoted file names, anything under a link in the base, more
than 200 files and patches over 128 KiB. A fix archive may be at most twice
the size of the base release's archive; the box checks that again.

## Release assets

| Asset | Content |
|---|---|
| `ftw-linux-{amd64,arm64}.tar.gz` | The patched Core, in the same layout as a srcfl/ftw release. |
| `ftw-linux-{amd64,arm64}.tar.gz.sha256` | Its checksum. |
| `ftw-fix.json` | Fix id, tag, base tag and commit, fix commit, state schema, files changed, the patch's SHA-256, archive SHA-256 and size per architecture, and the build run. |
| `fix.patch` | The patch as Cloud received it. |

The box reads `ftw-fix.json` and shows the files and the patch hash to the
owner on Settings → System before they keep a fix.

## Setup

In this repository's settings:

- Environment `ftw-cloud`, with deployment branches limited to `main`:
  - variable `FTW_FIX_CLOUD_URL`, the FTW Cloud base URL (https);
  - secret `FTW_FIX_CLOUD_TOKEN`, the same 64 hex characters Cloud reads
    from `FTW_FIX_CI_TOKEN`.
- Protect `main`. Only reviewed changes may reach the workflow.
- Use GitHub-hosted runners only. Never add a self-hosted runner: the test
  job runs untrusted code.
- Turn on release immutability, so a published candidate cannot change.
- Add a tag ruleset that targets `*-fix.*` and stops updates, deletions
  and force pushes, with no bypass. It cannot stop creation as well:
  GitHub does not accept GitHub Actions as a bypass actor, so a creation
  rule would also stop the workflow's own release. Creation is limited by
  who can write here (the organization's admins). With immutable releases,
  a published candidate and its tag never change, and the box checks every
  archive against the SHA-256 that FTW Cloud got from the build job, so a
  release made by hand fails on the box.

Cloud dispatches with a fine-grained token that has Actions: write on this
repository only (`FTW_FIX_DISPATCH_TOKEN`). Cloud's `-fix-repo` flag names
this repository.

## Develop

```sh
python3 -m unittest discover -s scripts -p 'test_*.py'
```

The helper reads patches, archives and logs as data. It never runs them.

## License

GNU AGPL v3 only, with the Energyplan combination permission, as in
[LICENSE](LICENSE). It is the same license as FTW Core. Each release archive
carries Core's own LICENSE, NOTICE and third-party notices.
