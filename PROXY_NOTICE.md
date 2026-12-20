# IETT Upstream Proxy Notice / Proxy Trafiği Bilgilendirmesi

[🇹🇷 Türkçe](#-türkçe) | [🇬🇧 English](#-english)

---

## 🇹🇷 Türkçe

Bu bilgilendirme metni, İBB / İETT sunucularına (`api.ibb.gov.tr`, `ntcapi.iett.istanbul`, `iett.istanbul`) `iett-middle` servisinden doğrudan veya yalnızca SOAP için yetkili proxy ağ geçitlerinden yönlendirilen ağ istekleri (`User-Agent: iett-middle/... (+https://github.com/pcislocked/iett-middle/blob/master/PROXY_NOTICE.md; contact: admin@pcislocked.net)`, `From: admin@pcislocked.net`) için hazırlanmıştır.

### 1. Bu İstekler Nedir?
`iett-middle`, İstanbul Büyükşehir Belediyesi'nin [Açık Veri Portalı](https://data.ibb.gov.tr/) lisansı (CC-BY 4.0) kapsamında geliştirilen açık kaynaklı, kar amacı gütmeyen sivil bir toplu taşıma API proxy'si ve önbellekleme servisidir. [İETT PWA](https://github.com/pcislocked/iett-pwa) ve [Home Assistant](https://github.com/pcislocked/iett-hacs) kullanıcılarına anlık otobüs ve hat bilgilerini optimize ederek ulaştırır.

### 2. Neden Proxy / Konut Ağ Geçidi Kullanılıyor?
Bulut veri merkezlerinden (örn. Avrupa sunucuları) belediye SOAP servislerine (`api.ibb.gov.tr`) yapılan doğrudan bağlantılarda zaman zaman yaşanan yurt dışı ağ tıkanıklıkları, coğrafi paket düşüşleri veya rota engellemeleri durumunda; hizmetin kesintiye uğramaması adına **yalnızca doğrudan SOAP bağlantısı başarısız olduğunda** ikincil Türkiye konut ağ geçitleri (proxy) yedek hat olarak devreye girer. `ntcapi.iett.istanbul` ve `iett.istanbul` istekleri hiçbir zaman bu proxy havuzundan yönlendirilmez; yalnızca doğrudan bağlantı kullanır.

### 3. Sunucu Yükünü Önleme & Katı Hız Sınırlamaları (Rate Limiting)
İBB / İETT altyapısını ve aracı ağ geçitlerini korumak için sistemimiz son derece korumacı güvenlik kurallarıyla çalışır:
* **Doğrudan Hat Önceliği:** Doğrudan SOAP bağlantısı düzenli aralıklarla test edilir; doğrudan erişim mümkün olduğu anda proxy kullanımı derhal durdurulur.
* **Global Giden NTCAPI Hız Limiti, Eşzamanlılık & Devre Kesici:** `ntcapi.iett.istanbul` yönüne global eşzamanlılık (en fazla 4 istek; bunun en fazla 2 eşzamanlı isteği ve 60 saniyede en fazla 15 isteği kontrollü dış REST/MCP trafiğine ayrılır), en az 350 ms aralık, 60 saniyelik kayan pencerede en fazla 60 istek (1.0 req/sn) bütçesi, hızlı bağlantı zaman aşımı (1.5s connect / 4s total) ve 403/429 veya ardışık 3 bağlantı/zaman aşımı hatasında 120 saniyelik otomatik devre kesici (circuit breaker) uygulanır.
* **Sıkı SOAP Proxy Aralık Kısıtı:** Yalnızca `api.ibb.gov.tr` SOAP yedek proxy havuzunda, proxy başına ardışık istekler arasında **en az 2 saniye** zorunlu bekleme, 2 dakikada **en fazla 45 istek** tavanı, en fazla 3 saniye kuyruk bekleme sınırı ve istek başına en fazla 2 proxy denemesi uygulanır.
* **Agresif Önbellekleme & Kontrollü Dış Erişim:** Filo (30s), hat otobüsleri (15s + 90s stale), durak varışları (30s), hat üst verisi (6 saat) ve durak listeleri (24 saat) bellek içinde önbelleğe alınır. `iett.pcislocked.net/v1/*` yalnızca resmi PWA içindir; dış erişim yalnızca `iettapi.pcislocked.net` üzerinden kapsamlı `X-API-Key` REST erişimi ve hız sınırlı `/mcp` uç noktasıyla kontrollü olarak sunulur ([PUBLIC_USAGE_POLICY.txt](./PUBLIC_USAGE_POLICY.txt)).

### 4. İletişim & Koordinasyon
Trafik akışımızla ilgili herhangi bir teknik öneri, soru, hız ayarı veya kapatma talebiniz için doğrudan iletişime geçebilirsiniz:
* **E-posta:** `admin@pcislocked.net`
* **Depo:** [https://github.com/pcislocked/iett-middle](https://github.com/pcislocked/iett-middle)
* **Kullanım Politikası:** [PUBLIC_USAGE_POLICY.txt](./PUBLIC_USAGE_POLICY.txt)
* **İletişim / Issues:** [https://github.com/pcislocked/iett-middle/issues](https://github.com/pcislocked/iett-middle/issues)

---

## 🇬🇧 English

This notice clarifies incoming requests directed to IBB / IETT servers (`api.ibb.gov.tr`, `ntcapi.iett.istanbul`, `iett.istanbul`) originating directly from `iett-middle` or its authorized SOAP-only proxy relays (`User-Agent: iett-middle/... (+https://github.com/pcislocked/iett-middle/blob/master/PROXY_NOTICE.md; contact: admin@pcislocked.net)`, `From: admin@pcislocked.net`).

### 1. What is this service?
`iett-middle` is an open-source, non-commercial public transit API cache and proxy service developed under the Istanbul Metropolitan Municipality [Open Data License](https://data.ibb.gov.tr/license) (CC-BY 4.0). It powers the open-source [IETT PWA](https://github.com/pcislocked/iett-pwa) and [Home Assistant](https://github.com/pcislocked/iett-hacs) integrations for Istanbul commuters.

### 2. Why are requests routed via proxy?
Due to transient inter-datacenter routing issues, European cloud packet drops, or upstream geo-filtering affecting `api.ibb.gov.tr` SOAP endpoints, fallback Turkish residential relays (proxies) are utilized **strictly for SOAP when direct connections fail**, ensuring high availability for public transit riders. Requests to `ntcapi.iett.istanbul` and `iett.istanbul` are never routed through this proxy pool and use direct connections only.

### 3. Server Protection & Strict Rate Limiting
To ensure zero operational impact on IBB / IETT infrastructure:
* **Direct-First Priority:** Direct SOAP connectivity is probed periodically; proxy routing is immediately vacated the moment direct connectivity is healthy.
* **Global Outbound NTCAPI Governor & Circuit Breaker:** Outbound calls to `ntcapi.iett.istanbul` enforce global concurrency caps (max 4 in-flight, of which at most 2 concurrent and 15 req / 60s are allocated to controlled external REST/MCP traffic), 350 ms minimum spacing, a 60 req / 60s rolling-window budget (1.0 req/s), fast timeouts (1.5s connect / 4s total), and an automatic 120s circuit breaker on HTTP 403/429 or 3 consecutive connect/timeout failures.
* **Mandatory SOAP Proxy Spacing & Window Cap:** SOAP-only proxies enforce a mandatory **2.0-second spacing**, maximum **45 requests per 2-minute rolling window** per gateway, a 3.0s max queue wait cap, and max 2 proxy attempts per request.
* **Aggressive In-Memory Caching & Controlled External Access:** Heavy TTL caching (15 seconds to 24 hours) shields upstream municipal servers from redundant queries. `iett.pcislocked.net/v1/*` remains strictly PWA-only, while external access is limited to controlled `X-API-Key` REST access and rate-limited `/mcp` on `iettapi.pcislocked.net` under [PUBLIC_USAGE_POLICY.txt](./PUBLIC_USAGE_POLICY.txt).

### 4. Contact & Inquiries
For operational inquiries, rate-limit adjustments, or takedown requests:
* **Email:** `admin@pcislocked.net`
* **Repository:** [https://github.com/pcislocked/iett-middle](https://github.com/pcislocked/iett-middle)
* **Public Usage Policy:** [PUBLIC_USAGE_POLICY.txt](./PUBLIC_USAGE_POLICY.txt)
* **Issues:** [https://github.com/pcislocked/iett-middle/issues](https://github.com/pcislocked/iett-middle/issues)
