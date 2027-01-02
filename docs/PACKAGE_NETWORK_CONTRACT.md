# Package network protocol compatibility

UDS Core 1.5.0 treats `remoteProtocol: TLS` and `HTTP` as external Istio
ServiceEntry modes. Its validating webhook rejects either mode when combined
with `remoteNamespace` or `remoteSelector`. Namespaced Kubernetes destinations
instead use the transport protocols `TCP` or `UDP`.

The five application Packages in each documented static family
(`configs/packages/` and `uds-packages/`) and the shared Helm helper retain the declared Keycloak
namespace, pod label selector and port 8443, but declare TCP for that L4 rule.
This is an admission compatibility correction. It does not disable application
TLS, add remote hosts/CIDRs, remove selectors, broaden namespaces or prove that
the destination is reachable. The operator's NetworkPolicy generator itself
maps TLS/HTTP to TCP; TCP makes the intended transport explicit without claiming
an external ServiceEntry for a pod selector.

## Open OIDC route gap

Port 8443 is a pre-existing, unqualified destination. The pinned Keycloak Service
exposes HTTP 8080 and metrics 9000, and its pod declares no 8443 port. Core's
Keycloak Package exposes `sso` through the tenant gateway to `keycloak-http:8080`.
Fleet's configured issuer is `https://sso.<domain>/realms/uds`, so its intended
HTTPS path is through the tenant ingress, not a demonstrated Keycloak pod listener
on 8443. Core's own Authservice Package uses a tenant-gateway namespace/label
selector for its Keycloak route.

Changing the port to 8080 would not establish that HTTPS issuer route and could
change the application's TLS boundary. Replacing the destination with the tenant
gateway also needs explicit host/authentication and trust validation. Neither is
silently performed by this admission fix. A subsequent route change must preserve
the application's HTTPS issuer and verify the intended destination, certificate
trust, authorization and credential flow with real workloads. No application
connectivity, browser login or production readiness is claimed here.

The existing regression suite checks every named-destination rule and the exact
preserved Keycloak selector/port in all 12 static Packages and actual Helm
default/dev/staging/prod/custom-domain output (42 Package objects). The manual
family's additional Peat gRPC rule and annotations remain intact. The two design
examples use the same admitted transport contract. This complements the full upstream
schema check: webhook semantic constraints are stricter than JSON Schema alone.

Pinned Core commit: `ab4d223e98de265643110d5703d326f41275fccf`.

- [Webhook validator](https://github.com/defenseunicorns/uds-core/blob/ab4d223e98de265643110d5703d326f41275fccf/src/pepr/operator/crd/validators/package-validator.ts)
- [NetworkPolicy generator](https://github.com/defenseunicorns/uds-core/blob/ab4d223e98de265643110d5703d326f41275fccf/src/pepr/operator/controllers/network/generate.ts)
- [Keycloak Service](https://github.com/defenseunicorns/uds-core/blob/ab4d223e98de265643110d5703d326f41275fccf/src/keycloak/chart/templates/service-http.yaml)
- [Keycloak Package](https://github.com/defenseunicorns/uds-core/blob/ab4d223e98de265643110d5703d326f41275fccf/src/keycloak/chart/templates/uds-package.yaml)
- [Keycloak pod ports](https://github.com/defenseunicorns/uds-core/blob/ab4d223e98de265643110d5703d326f41275fccf/src/keycloak/chart/templates/statefulset.yaml)
- [Authservice gateway rule](https://github.com/defenseunicorns/uds-core/blob/ab4d223e98de265643110d5703d326f41275fccf/src/authservice/chart/templates/uds-package.yaml)
