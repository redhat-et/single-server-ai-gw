# Quay image digest refresh

The **Quay image digest refresh** workflow runs daily at 06:23 UTC and through **Actions → Quay image digest refresh → Run workflow** (select `main`). Refresh runs only in `redhat-et/single-server-ai-gw` on `refs/heads/main`. Runs are serialized and update one aggregate PR from `automation/quay-image-digests` to `main`; there is no auto-merge. A no-op scan creates no new PR or commit. The publisher reconciles an existing automation PR with the current diff, including closing it when no changes remain.

A separate checkout of `redhat-et/enmaas-helm` at `main` lives in `_image-catalog`. The catalog is `_image-catalog/charts/enmaas/values.yaml`; its revision is `git -C _image-catalog rev-parse HEAD`. It is never included in the PR.

The updater discovers Quay image repositories from Helm main’s values catalog and resolves each repository’s `main` tag to an immutable `sha256:` image digest. It skips migration images and other registries. It updates matching full image references across tracked UTF-8 files outside `.github/workflows/`, along with chart digest pins where present. Tag-only YAML definitions receive a digest pin. Digest scalars using YAML anchors are rejected before any file writes; use independent explicit pins for these assets. Companion source revisions are updated only for the installer map supported by the updater. New repositories must first enter the Helm catalog; this is not a general registry or dependency updater.

An image digest identifies registry image content; it is **not a Git commit SHA**. OCI metadata can identify a source repository and source revision. Those source revisions and the catalog Git revision are provenance information, not interchangeable with image digests. Review the Markdown report for resolved images, revisions, changes, and skips.

The report is written to `$RUNNER_TEMP/image-refresh-report.md`, copied to the workflow job summary, and used as the PR body. It is not committed. Before publication, the `assets` step generates a multiline `git ls-files` output and passes it as the publisher’s `add-paths`. Every tracked asset outside `.github/workflows/`, including newly tracked root files, is covered automatically. Workflow files are excluded independently by both the scanner and the publication pathspec. The untracked `_image-catalog` checkout and temporary reports are excluded, including on no-op runs; the publisher still runs to reconcile an existing PR.

## Detection and validation

Daily/manual refresh detects newly published `main` images and proposes digest changes; it does not prove runtime compatibility or deploy anything. Review the report and diff, approve required CI runs, and run the applicable deployment/integration checks before merging. The separate read-only test job runs on PRs targeting `main` and pushes to `main`:

```sh
python3 -m unittest discover -s tests/ci -p 'test_*.py'
```

For a local preview, install Python 3, PyYAML, and skopeo (on Ubuntu: `sudo apt-get install python3-yaml skopeo`), then run:

```sh
python3 scripts/ci/update_images.py \
  --catalog CATALOG_PATH \
  --catalog-revision CATALOG_GIT_SHA \
  --report /tmp/image-refresh-report.md
```

Use the catalog path and checked-out catalog revision described above. The default is a dry run; add `--apply` to update tracked repository files. Reports remain outside the repository.

## Repository setup and permissions

Enable GitHub Actions and permit the pinned `actions/checkout` and `peter-evans/create-pull-request` actions. The publisher is pinned to [create-pull-request v7.0.8](https://github.com/peter-evans/create-pull-request/releases/tag/v7.0.8), commit `271a8d0340265f705b14b6d32b9829c1cb33d45e` (verified against the official GitHub tag API).

The refresh job uses the predefined `${{ github.token }}` with `contents: write` and `pull-requests: write`; tests receive only `contents: read`. No custom token, PAT, GitHub App, or Quay credentials are required. All checkouts disable credential persistence. Enable **Settings → Actions → General → Workflow permissions → Allow GitHub Actions to create and approve pull requests**, subject to organization policy. This workflow never approves or merges PRs. See [GitHub repository Actions settings](https://docs.github.com/en/repositories/managing-your-repositorys-settings-and-features/enabling-features-for-your-repository/managing-github-actions-settings-for-a-repository).

Workflow files are never image-update targets. In single-server-ai-gw, CI reads immutable image constants from `scripts/pricetag/install.py` using `scripts/ci/image_ref.py`. That helper parses literal assignments without importing or executing the installer, rejects ambiguous or mutable references, and prints the selected image for a step-local shell variable. Image updates change the installer pin and companion revision; CI consumes the new pin without changing workflow YAML. Helm continues to read its chart values directly. The one-time workflow wiring is part of the setup PRs, not generated image-update PRs.

As documented by GitHub in December 2026, PRs created or updated using `GITHUB_TOKEN` can trigger `opened`, `synchronize`, and `reopened` workflow runs in an approval-required state. A maintainer with write access may need to select **Approve workflows to run**. That is a GitHub automation restriction, independent of image detection; these workflows do not bypass it. Pushes made with the built-in token generally do not trigger new push workflows. See [GitHub’s token trigger rules](https://docs.github.com/en/actions/concepts/security/github_token).
