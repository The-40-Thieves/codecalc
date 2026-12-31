# Releasing codecalc

The org convention (see the organization's CONTRIBUTING): semver tags `vX.Y.Z`, one GitHub Release per tag, and the Release body is the changelog excerpt for that version. The product page at <https://the40thieves.dev/codecalc/> reads the latest GitHub Release, so a tag without a Release does not appear there.

## Steps

1. Write the new version everywhere it is declared, and land that through a pull request like any other change. `python3 scripts/check_version.py` compares these and names the ones that differ:
   - `version` in `pyproject.toml`, `executor/Cargo.toml` and `mcpb/manifest.json`;
   - `version` and the `codecalc[full]==X.Y.Z` pin in `mcpb/pyproject.toml`;
   - `__version__` in `codecalc/__init__.py`;
   - `ARG CODECALC_VERSION` in `docker/mcp-server.Dockerfile`;
   - both versions in the "Published as" note of `README.md`;
   - a `## [X.Y.Z] — YYYY-MM-DD` heading in `CHANGELOG.md`, right under `## [Unreleased]`, so that the entries there become this version's. The brackets are needed: the script does not see a heading without them.

   It does not read these, which need the version too: `server.json` and `SECURITY.md` (twice each), `docs/security/ostif-application.md`, the links at the end of `CHANGELOG.md` (a new `[X.Y.Z]`, and `[Unreleased]` compared with `vX.Y.Z`), and the lock files. These commands rewrite those:

   ```bash
   uv lock
   cargo update --manifest-path executor/Cargo.toml -p codecalc-exec
   cargo update --manifest-path executor/fuzz/Cargo.toml -p codecalc-exec
   ```
2. Tag the merge commit on `main` and push the tag:

   ```bash
   git tag -s vX.Y.Z -m "codecalc vX.Y.Z"
   git push origin vX.Y.Z
   ```

3. `release.yml` builds the wheels and binaries for the tag, verifies each wheel in a clean environment, and creates the GitHub Release with the artifacts and checksums attached.
4. Edit the Release body so it is the `CHANGELOG.md` section for this version, nothing else. The hub shows the first paragraph of it.
5. Publish to the registries. The tag push does not do this: it takes a dispatch, made from the tag.

   ```bash
   gh workflow run release.yml --ref vX.Y.Z -f publish_to_pypi=true -f publish_to_crates=true
   ```

   Without `--ref vX.Y.Z` the run starts from `main`, and the PyPI, crates.io and MCP Registry jobs are skipped. On the tag, each of them first checks that the tag names the version in the tree. Add `-f publish_to_mcp_registry=true` to update the MCP Registry in the same run. The TestPyPI rehearsal (`-f publish_to_testpypi=true`) runs from any ref.
6. Confirm the PyPI publish finished and `uvx 'codecalc[full]' --version` reports the new version.

## Updating the PyPI publisher image

Both PyPI jobs run `ghcr.io/pypa/gh-action-pypi-publish` by digest. `scripts/data/pypi_publisher_image.json` records which image was reviewed, and `scripts/check_publisher_image.py` stops the release when `release.yml` runs anything else. To move to a new version:

1. **Source.** Pick the release tag, resolve it to a commit, and read the diff of that repository since the recorded `source_commit`. Look at `action.yml` for new inputs or changed defaults: a `docker://` step gets none of them, so a new one has to be added to `expected_job()` in the script.
2. **Producer.** On that repository's Actions tab, open the build-and-push run for the tag. Its push log prints `<commit>: digest: sha256:...`. Several runs can push the same commit tag with different digests, so note the run whose digest matches step 3.
3. **Digest.** Ask the registry, without running the image:

   ```bash
   docker buildx imagetools inspect --raw ghcr.io/pypa/gh-action-pypi-publish:<commit> | sha256sum
   ```

   It must equal the digest in the producer's log. If it does not, stop.
4. Update the record, then both steps in `release.yml`. `python3 scripts/check_publisher_image.py` prints how each job differs from the one it expects. Run `python3 tests/test_publisher_image.py`. The pull request then asks the registry for the image (`publisher-image` workflow), and the release asks again before it uploads.
5. Rehearse with `publish_to_testpypi` before the next real publish.

As of v1.14.3 PyPA publishes no signed attestation for this image, so steps 1 to 3 are a comparison of public logs and registry bytes, not a verified signature.

## What the hub reads

`hub.json` at the repository root (tagline, one measured claim with its source and date, install snippets per client, docs path). Update the claim's `measured_on` date whenever the number behind it is re-measured; the hub build rejects placeholder copy.
