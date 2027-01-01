# IETT Upstream Proxy Notice / Proxy Trafiği Bilgilendirmesi

[🇹🇷 Türkçe](#-türkçe) | [🇬🇧 English](#-english)

---

## 🇹🇷 Türkçe

Bu bilgilendirme metni, İBB / İETT sunucularına (`api.ibb.gov.tr`, `tkmservices.ibb.gov.tr`, `ntcapi.iett.istanbul`, `iett.istanbul`) `iett-middle` servisinden doğrudan veya yetkili yedek ağ geçitleri üzerinden yönlendirilen ağ istekleri (`User-Agent: iett-middle/... (+https://github.com/pcislocked/iett-middle/blob/master/PROXY_NOTICE.md; contact: admin@pcislocked.net)`, `From: admin@pcislocked.net`) için hazırlanmıştır.

### 1. Bu İstekler Nedir?
`iett-middle`, İstanbul Büyükşehir Belediyesi'nin [Açık Veri Portalı](https://data.ibb.gov.tr/) lisansı (CC BY 4.0) kapsamında geliştirilen açık kaynaklı, kâr amacı gütmeyen bir toplu taşıma API ve önbellekleme servisidir. [İETT PWA](https://github.com/pcislocked/iett-pwa) bu servisi kullanır. [Home Assistant entegrasyonu](https://github.com/pcislocked/iett-hacs) v2.1 ile kaynaklara doğrudan bağlanır.

### 2. Neden Yedek Ağ Geçidi (Proxy) Kullanılıyor?
Doğrudan bağlantılarda zaman zaman yaşanan geçici ağ tıkanıklıkları veya erişim kesintileri nedeniyle hizmetin aksamaması için, **yalnızca `api.ibb.gov.tr` ve `tkmservices.ibb.gov.tr` doğrudan erişimi başarısız olduğunda** yetkili yedek ağ geçitleri devreye girer. `ntcapi.iett.istanbul` ve `iett.istanbul` istekleri hiçbir zaman yedek ağ geçidi üzerinden yönlendirilmez; yalnızca doğrudan bağlantı kullanır.

### 3. Sunucu Yükünü Önleme & Katı Hız Sınırlamaları (Rate Limiting)
İBB / İETT altyapısını korumak için sistemimiz katı hız sınırları ve önbellekleme kurallarıyla çalışır:
* **Doğrudan Hat Önceliği:** Doğrudan bağlantı düzenli aralıklarla yeniden kontrol edilir; doğrudan erişim mümkün olduğu anda yedek ağ geçidi kullanımı derhal durdurulur.
* **NTCAPI sınırları:** En fazla **12** eşzamanlı istek, ortalama **80 ms** yenileme aralığı (dahili PWA trafiği için `burst=8`, dış REST/MCP istekleri için `burst=1` ile en az **80 ms** aralık) ve 60 saniyede en fazla **180 istek**. Dış REST/MCP trafiği bu bütçenin en fazla **2** eşzamanlı isteğini ve dakikada **30** isteğini kullanabilir. HTTP 403/429 veya art arda bağlantı/zaman aşımı hataları **120 saniyelik** otomatik duraklama başlatır.
* **Kota yanıtlarına uyum:** HTTP 429 ve kota bildiren HTTP 500 `Policy Falsified` yanıtları ortak bekleme süresini başlatır. Varsa `Retry-After` dikkate alınır; aynı istek başka bir çıkış noktası üzerinden tekrarlanmaz.
* **Yedek Hat Hız Sınırlaması:** Yedek ağ geçidi üzerinden yönlendirilen isteklerde çıkış noktası başına ardışık istekler arasında en az **2 saniye** bekleme ve 2 dakikalık pencerede en fazla **45 istek** sınırı uygulanır.
* **Agresif Önbellekleme & Kontrollü Dış Erişim:** Filo (30s), trafik (30s), durak varışları (30s), hat otobüsleri (15s), duyurular (5 dk), sefer tarifeleri (1 saat), hat üst verisi (6 saat) ve durak listeleri (24 saat) bellek içinde önbelleğe alınır. `iett.pcislocked.net/v1/*` yalnızca resmi PWA içindir; dış erişim yalnızca `iettapi.pcislocked.net` üzerinden kapsamlı `X-API-Key` REST erişimi ve hız sınırlı `/mcp` uç noktasıyla kontrollü olarak sunulur ([PUBLIC_USAGE_POLICY.md](./PUBLIC_USAGE_POLICY.md)).

### 4. İletişim & Koordinasyon
Trafik akışımızla ilgili herhangi bir teknik öneri, soru, hız ayarı veya kapatma talebiniz için doğrudan iletişime geçebilirsiniz:
* **E-posta:** `admin@pcislocked.net`
* **Depo:** [https://github.com/pcislocked/iett-middle](https://github.com/pcislocked/iett-middle)
* **Kullanım Politikası:** [PUBLIC_USAGE_POLICY.md](./PUBLIC_USAGE_POLICY.md)
* **İletişim / Issues:** [https://github.com/pcislocked/iett-middle/issues](https://github.com/pcislocked/iett-middle/issues)

---

## 🇬🇧 English

This notice clarifies incoming requests directed to IBB / IETT servers (`api.ibb.gov.tr`, `tkmservices.ibb.gov.tr`, `ntcapi.iett.istanbul`, `iett.istanbul`) originating directly from `iett-middle` or its authorized fallback relays (`User-Agent: iett-middle/... (+https://github.com/pcislocked/iett-middle/blob/master/PROXY_NOTICE.md; contact: admin@pcislocked.net)`, `From: admin@pcislocked.net`).

### 1. What is this service?
`iett-middle` is an open-source, non-commercial transit cache and API proxy under the Istanbul Metropolitan Municipality [Open Data License](https://data.ibb.gov.tr/license) (CC BY 4.0). It powers the [IETT PWA](https://github.com/pcislocked/iett-pwa). The [Home Assistant integration](https://github.com/pcislocked/iett-hacs) connects directly to upstream services as of v2.1.

### 2. Why are fallback relays used?
To maintain availability during transient routing or connectivity failures, authorized fallback egress relays are used **strictly for `api.ibb.gov.tr` and `tkmservices.ibb.gov.tr` when direct connections fail**. Requests to `ntcapi.iett.istanbul` and `iett.istanbul` are never relayed and use direct connections only.

### 3. Server Protection & Strict Rate Limiting
To minimize operational impact on IBB / IETT infrastructure:
* **Direct-First Priority:** Direct connectivity is probed periodically; fallback relays are immediately vacated as soon as direct connectivity is healthy.
* **NTCAPI limits:** Up to **12** concurrent requests, an **80 ms** average refill interval (`burst=8` for internal PWA traffic vs. `burst=1` strict minimum spacing for external/MCP dispatches), and at most **180 requests per rolling minute**. Within that budget, external REST/MCP traffic is capped at **2** concurrent requests and **30 per minute**. HTTP 403/429 or repeated connection/timeout failures trigger an automatic **120-second** cooldown.
* **Upstream throttling compliance:** HTTP 429 and rate-limit HTTP 500 `Policy Falsified` responses trigger shared backoff. The client honors `Retry-After` when present and does not retry the same request across alternate egress paths.
* **Fallback Relay Throttling:** Fallback relays enforce a minimum **2.0-second** spacing and a rolling cap of **45 requests per 2 minutes** per egress gateway.
* **Aggressive In-Memory Caching & Controlled External Access:** Heavy TTL caching (15 seconds to 24 hours across live fleet, traffic, arrivals, announcements, schedules, route metadata, and stop catalogs) shields upstream municipal servers from redundant queries. `iett.pcislocked.net/v1/*` remains strictly PWA-only, while external access is limited to controlled `X-API-Key` REST access and rate-limited `/mcp` on `iettapi.pcislocked.net` under [PUBLIC_USAGE_POLICY.md](./PUBLIC_USAGE_POLICY.md).

### 4. Contact & Inquiries
For operational inquiries, rate-limit adjustments, or takedown requests:
* **Email:** `admin@pcislocked.net`
* **Repository:** [https://github.com/pcislocked/iett-middle](https://github.com/pcislocked/iett-middle)
* **Public Usage Policy:** [PUBLIC_USAGE_POLICY.md](./PUBLIC_USAGE_POLICY.md)
* **Issues:** [https://github.com/pcislocked/iett-middle/issues](https://github.com/pcislocked/iett-middle/issues)
