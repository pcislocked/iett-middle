# IETT Middle Privacy Policy and Data Protection Notice

**Last updated:** 20 December 2026  
**Scope:** `iett.pcislocked.net`, `iettapi.pcislocked.net`, and the pcislocked-hosted iett-middle service

This notice explains the data-processing boundaries of the open-source iett-middle service and the IETT PWA that connects to it. The project is independent and is not an official IETT application. This notice covers the hosted service. If you deploy iett-middle yourself, your installation's operator controls its own processing, logs, and retention. This is general information, not legal advice or a claim of formal KVKK/GDPR certification.

## 1. Controller and contact

For the hosted service, pcislocked is the controller for the processing described here. IETT, IBB, map providers, and other upstream data providers may be independent controllers for processing in their own systems. For privacy questions, data-subject requests, or security reports, email [legal@pcislocked.net](mailto:legal@pcislocked.net). State which service the request concerns and provide only the information needed for a secure response.

## 2. PWA, API, and separate deployments

- The PWA requests stop, route, vehicle, announcement, and timetable data from the hosted iett-middle API.
- Middle obtains data from IETT, IBB, and related official transit sources and may cache it for a bounded TTL.
- The separate iett-hacs Home Assistant integration can connect directly from a Home Assistant host to upstream services. See the [HACS policy](https://github.com/pcislocked/iett-hacs/blob/master/docs/PRIVACY_POLICY.en.md).
- X-API-Key and quota rules for REST and MCP consumers are described in the [public usage policy](../PUBLIC_USAGE_POLICY.txt).

## 3. Data categories, collection methods, purposes, and legal bases

| Data category | Collection method and source | Purpose | KVKK/GDPR basis where applicable |
|---|---|---|---|
| Browser preferences, favorites, pinned stops, and history | Written by the PWA to the user's browser | Preserve the requested local experience | Requested service and legitimate interests |
| Approximate location | Browser geolocation prompt after user permission | Find nearby stops | Consent and, where appropriate, requested service |
| Stop, route, vehicle, direction, and timetable queries | HTTPS requests caused by user actions | Produce transit responses | Requested service and legitimate interests |
| IP, time, path, status, client/browser and limited security fields | Gateway, WAF, and server-access logs | Availability, rate limiting, abuse prevention, and incident review | Security, legitimate interests, and legal obligations |
| X-API-Key and quota data | External API request and its key | Scoped access and resource protection | Legitimate interests and security |
| Email and request content | Sent directly by the user | Support, data-subject requests, and dispute handling | Requested response, legal obligations, and legitimate interests |

We do not seek sensitive personal data. Do not send unnecessary identity, health, financial, or other sensitive information in a backup, API request, or support message.

## 4. Location and warm-index behavior

For nearby-stop queries, approximate coordinates are sent to iett-middle. Middle first performs the lookup using its current local stop index. If the required data is not available locally or must be refreshed, the lookup may be forwarded to the relevant IETT source to produce the result. No location history or user profile is created. Location is optional. The PWA user can deny permission, choose a mock location, or select a point on the map.

## 5. Hosted access logs and security

Requests to `iett.pcislocked.net` and `iettapi.pcislocked.net` may expose an IP or gateway client address, time, URL path, method, status code, browser/protocol details, request identifier, quota fields, and other limited technical data needed for security review. These records operate the service, protect IETT/IBB upstream sources, prevent DDoS and bot attacks, enforce rate limits, diagnose failures, and investigate incidents. They are not used for advertising or behavioral profiling.

Routine security logs follow the active hosting, WAF, and observability configuration. The hosted service's documented routine target is no more than 14 days. A legal obligation, active investigation, abuse event, or dispute may require longer retention. Records are deleted or anonymized when the purpose ends. Hosting, WAF, observability, and log-management providers may process them only as needed to operate and secure the hosted service. An edge-security layer may use strictly necessary security cookies or similar tokens. They are not advertising identifiers.

## 6. Transit, map, and other providers

Middle obtains data from IETT, IBB, and related official transit sources and uses bounded caches to reduce upstream load. IETT and IBB may process access records under their own policies and remain responsible for their systems. Map tiles are requested directly by the PWA browser from the selected provider. Standard views may use CARTO/OpenStreetMap-based tiles and satellite views may use Esri World Imagery. The provider's own IP, tile, and cookie policy applies.

## 7. Sharing, processors, and international transfers

Data is shared only as needed to obtain IETT/IBB data, operate hosting and gateways, provide security and observability, comply with a lawful authority request, investigate abuse, or protect legal rights. Hosting, WAF, security, monitoring, and log-management vendors may act as processors under their service terms. Some providers may operate outside Türkiye or the EEA. Where a transfer is required, the applicable legal transfer condition and appropriate contractual or other safeguard are assessed. Data is not sold or rented for marketing.

## 8. Retention and deletion

| Data | Retention approach |
|---|---|
| PWA browser records | Until the user/browser deletes them or the PWA is reset |
| Transit cache | Endpoint-specific bounded TTL |
| Hosted security access logs | Active configuration, with a documented routine target of no more than 14 days |
| X-API-Key and quota records | As needed for resource protection and security |
| Support and data-subject correspondence | As needed to answer the request, protect the service, and meet legal obligations |

Browser data can be removed through PWA Settings or browser controls. For hosted log or correspondence deletion/anonymization requests, email legal@pcislocked.net.

## 9. External API keys

An X-API-Key may be associated with the requesting application and its quota. The key does not close public data. It prevents uncontrolled scraping and retry loops from causing upstream IP bans or throttling, preserving free and sustainable access for riders and community developers. Keep keys out of browser code, public repositories, and URLs.

## 10. Children and automated decisions

The service is not an account or profiling service directed at children, and we do not knowingly request children's data. Contact legal@pcislocked.net if a child's data was sent unintentionally. The service does not make legal or similarly significant automated decisions. Bot, rate-limit, and security checks may restrict access only to protect the service.

## 11. Rights

Under KVKK, you may have rights to learn whether data is processed, request information about purposes and recipients, correct incomplete or inaccurate data, request deletion, destruction, or anonymization where the conditions apply, ask that relevant notices be passed to recipients, object to an exclusively automated analysis, and seek compensation for unlawful processing. Where GDPR applies, you may also have rights of access, rectification, erasure, restriction, objection, portability where applicable, withdrawal of consent, and complaint to a competent supervisory authority. Requests go to legal@pcislocked.net and are handled with proportionate identity verification within applicable legal time limits.

## 12. Changes

We update this notice when the service, providers, or applicable law changes. The date at the top is revised for material changes.
