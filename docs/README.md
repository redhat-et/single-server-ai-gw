# Single Server AI Gateway operator documentation

This site publishes the Single Server AI Gateway repository's **operator and test runbooks**. The
deployment and usage guides for users are maintained in
[enmaas-docs](https://redhat-et.github.io/enmaas-docs/):

- [Choose a deployment](https://redhat-et.github.io/enmaas-docs/deploy/)
- [Use Single Server AI Gateway](https://redhat-et.github.io/enmaas-docs/use/quickstart/)
- [Client setup](https://redhat-et.github.io/enmaas-docs/clients/)
- [Guides](https://redhat-et.github.io/enmaas-docs/quickstarts/architecture-walkthrough/)
- [Operate](https://redhat-et.github.io/enmaas-docs/operate/users-budgets/)

## Testing runbooks

- [Testing guide](testing/README.md)
- [AWS VM runbook](testing/aws.md)
- [AWS operations](testing/aws-operations.md)
- [AWS PriceTag runbook](testing/aws-pricetag.md)
- [Mock provider tests](testing/mocked-provider.md)
- [PriceTag pilot limits and qualification](testing/pricetag.md)
- [Standalone model registry security audit](development/model-registry-security-audit.md)
- [PriceTag performance procedure](testing/pricetag-perf.md)

## Development notes

- [Documentation site](development/documentation-site.md)
- [MaaS and PriceTag image publication](development/pricetag-images.md)
- [PriceTag gateway routing](development/pricetag-routing.md)
- [Image refresh automation](development/image-refresh.md)

## Preview locally

```console
scripts/docs/serve build
scripts/docs/serve
```
