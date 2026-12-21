# Documentation site

This site publishes the Mini repository's operator and test runbooks. User-facing
deployment and usage guides are maintained in
[enmaas-docs](https://redhat-et.github.io/enmaas-docs/).

Documentation is staged into `.docs-build` and rendered with MkDocs Material.

```console
scripts/docs/serve build
scripts/docs/serve
```

GitHub Pages deploys from `main` with
[pages.yml](https://github.com/redhat-et/single-server-ai-gw/blob/main/.github/workflows/pages.yml).
Pull requests run the same strict build but do not publish.
