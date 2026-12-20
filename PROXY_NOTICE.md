# IETT Upstream Proxy Notice / Proxy Trafiği Bilgilendirmesi

[🇹🇷 Türkçe](#-türkçe) | [🇬🇧 English](#-english)

---

## 🇹🇷 Türkçe

Bu bilgilendirme metni, İBB / İETT sunucularına (`api.ibb.gov.tr`, `ntcapi.iett.istanbul`, `iett.istanbul`) `iett-middle` servisinden doğrudan veya yalnızca SOAP için yetkili proxy ağ geçitlerinden yönlendirilen ağ istekleri (`User-Agent: iett-middle/... (+https://github.com/pcislocked/iett-middle/blob/master/PROXY_NOTICE.md; contact: admin@pcislocked.net)`, `From: admin@pcislocked.net`) için hazırlanmıştır.

### 1. Bu İstekler Nedir?
`iett-middle`, İstanbul Büyükşehir Belediyesi'nin [Açık Veri Portalı](https://data.ibb.gov.tr/) lisansı (CC BY 4.0) kapsamında geliştirilen açık kaynaklı, kâr amacı gütmeyen bir toplu taşıma API ve önbellekleme servisidir. [İETT PWA](https://github.com/pcislocked/iett-pwa) bu servisi kullanır. [Home Assistant entegrasyonu](https://github.com/pcislocked/iett-hacs) v2.1 ile kaynaklara doğrudan bağlanır.

### 2. Neden Proxy / Konut Ağ Geçidi Kullanılıyor?
Bulut veri merkezlerinden (örn. Avrupa sunucuları) belediye SOAP servislerine (`api.ibb.gov.tr`) yapılan doğrudan bağlantılarda zaman zaman yaşanan yurt dışı ağ tıkanıklıkları, coğrafi paket düşüşleri veya rota engellemeleri durumunda; hizmetin kesintiye uğramaması adına **yalnızca doğrudan SOAP bağlantısı başarısız olduğunda** ikincil Türkiye konut ağ geçitleri (proxy) yedek hat olarak devreye girer. `ntcapi.iett.istanbul` ve `iett.istanbul` istekleri hiçbir zaman bu proxy havuzundan yönlendirilmez; yalnızca doğrudan bağlantı kullanır.

### 3. Sunucu Yükünü Önleme & Katı Hız Sınırlamaları (Rate Limiting)
İBB / İETT altyapısını ve aracı ağ geçitlerini korumak için sistemimiz son derece korumacı güvenlik kurallarıyla çalışır:
* **Doğrudan Hat Önceliği:** Doğrudan SOAP bağlantısı düzenli aralıklarla test edilir; doğrudan erişim mümkün olduğu anda proxy kullanımı derhal durdurulur.
* **NTCAPI varsayılanları.** En fazla 6 eşzamanlı istek, istekler arasında en az 250 ms ve 60 saniyede en fazla 90 istek. Dış REST/MCP trafiği bu bütçenin en fazla 2 eşzamanlı isteğini ve dakikada 15 isteğini kullanabilir. Bağlantı için 1,5 saniye, toplamda 4 saniye beklenir. HTTP 403/429 veya art arda üç bağlantı ya da zaman aşımı hatası 120 saniyelik duraklama başlatır.
* **SOAP kota yanıtları.** HTTP 429 ve kota bildiren HTTP 500 `Policy Falsified` yanıtları ortak bekleme süresini başlatır. Varsa `Retry-After` dikkate alınır. Aynı istek başka bir proxy üzerinden tekrarlanmaz.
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
`iett-middle` is an open-source, non-commercial transit cache and API proxy under the Istanbul Metropolitan Municipality [Open Data License](https://data.ibb.gov.tr/license) (CC BY 4.0). It powers the [IETT PWA](https://github.com/pcislocked/iett-pwa). The [Home Assistant integration](https://github.com/pcislocked/iett-hacs) connects directly to upstream services as of v2.1.

### 2. Why are requests routed via proxy?
Due to transient inter-datacenter routing issues, European cloud packet drops, or upstream geo-filtering affecting `api.ibb.gov.tr` SOAP endpoints, fallback Turkish residential relays (proxies) are utilized **strictly for SOAP when direct connections fail**, ensuring high availability for public transit riders. Requests to `ntcapi.iett.istanbul` and `iett.istanbul` are never routed through this proxy pool and use direct connections only.

### 3. Server Protection & Strict Rate Limiting
To ensure zero operational impact on IBB / IETT infrastructure:
* **Direct-First Priority:** Direct SOAP connectivity is probed periodically; proxy routing is immediately vacated the moment direct connectivity is healthy.
* **NTCAPI defaults.** Up to 6 simultaneous requests, at least 250 ms apart and at most 90 requests per rolling minute. Within that budget, external REST/MCP traffic gets at most 2 concurrent requests and 15 per minute. Timeouts are 1.5 seconds to connect and 4 seconds total. HTTP 403/429 or three consecutive connection or timeout failures trigger a 120-second pause.
* **SOAP throttling.** HTTP 429 and rate-limit HTTP 500 `Policy Falsified` responses trigger shared backoff. The client takes `Retry-After` into account when present and stops trying other proxies for that request.
* **Mandatory SOAP Proxy Spacing & Window Cap:** SOAP-only proxies enforce a mandatory **2.0-second spacing**, maximum **45 requests per 2-minute rolling window** per gateway, a 3.0s max queue wait cap, and max 2 proxy attempts per request.
* **Aggressive In-Memory Caching & Controlled External Access:** Heavy TTL caching (15 seconds to 24 hours) shields upstream municipal servers from redundant queries. `iett.pcislocked.net/v1/*` remains strictly PWA-only, while external access is limited to controlled `X-API-Key` REST access and rate-limited `/mcp` on `iettapi.pcislocked.net` under [PUBLIC_USAGE_POLICY.txt](./PUBLIC_USAGE_POLICY.txt).

### 4. Contact & Inquiries
For operational inquiries, rate-limit adjustments, or takedown requests:
* **Email:** `admin@pcislocked.net`
* **Repository:** [https://github.com/pcislocked/iett-middle](https://github.com/pcislocked/iett-middle)
* **Public Usage Policy:** [PUBLIC_USAGE_POLICY.txt](./PUBLIC_USAGE_POLICY.txt)
* **Issues:** [https://github.com/pcislocked/iett-middle/issues](https://github.com/pcislocked/iett-middle/issues)
