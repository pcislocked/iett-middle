# IETT Upstream Proxy Notice / Proxy Trafiği Bilgilendirmesi

[🇹🇷 Türkçe](#-türkçe) | [🇬🇧 English](#-english)

---

## 🇹🇷 Türkçe

Bu bilgilendirme metni, İBB / İETT sunucularına (`api.ibb.gov.tr`, `ntcapi.iett.istanbul`) `iett-middle` servisinden doğrudan veya SOAP için yetkili proxy ağ geçitlerinden yönlendirilen ağ istekleri (`User-Agent: iett-middle/... (+https://github.com/pcislocked/iett-middle/blob/master/PROXY_NOTICE.md)`) için hazırlanmıştır.

### 1. Bu İstekler Nedir?
`iett-middle`, İstanbul Büyükşehir Belediyesi'nin [Açık Veri Portalı](https://data.ibb.gov.tr/) lisansı (CC-BY 4.0) kapsamında geliştirilen açık kaynaklı, kar amacı gütmeyen sivil bir toplu taşıma API proxy'si ve önbellekleme servisidir. [İETT PWA](https://github.com/pcislocked/iett-pwa) ve [Home Assistant](https://github.com/pcislocked/iett-hacs) kullanıcılarına anlık otobüs ve hat bilgilerini optimize ederek ulaştırır.

### 2. Neden Proxy / Konut Ağ Geçidi Kullanılıyor?
Bulut veri merkezlerinden (örn. Avrupa sunucuları) belediye SOAP servislerine (`api.ibb.gov.tr`) yapılan doğrudan bağlantılarda zaman zaman yaşanan yurt dışı ağ tıkanıklıkları, coğrafi paket düşüşleri veya rota engellemeleri durumunda; hizmetin kesintiye uğramaması adına **yalnızca doğrudan SOAP bağlantısı başarısız olduğunda** ikincil Türkiye konut ağ geçitleri (proxy) yedek hat olarak devreye girer. `ntcapi.iett.istanbul` ve `iett.istanbul` istekleri hiçbir zaman bu proxy havuzundan yönlendirilmez; yalnızca doğrudan bağlantı kullanır.

### 3. Sunucu Yükünü Önleme & Katı Hız Sınırlamaları (Rate Limiting)
İBB / İETT altyapısını ve aracı ağ geçitlerini korumak için sistemimiz son derece korumacı güvenlik kurallarıyla çalışır:
* **Doğrudan Hat Önceliği:** Doğrudan SOAP bağlantısı düzenli aralıklarla test edilir; doğrudan erişim mümkün olduğu anda proxy kullanımı derhal durdurulur.
* **Global Giden NTCAPI Hız Limiti & Eşzamanlılık Kısıtı:** `ntcapi.iett.istanbul` yönüne global eşzamanlılık (en fazla 4 istek), asgari istek aralığı, kayan pencere bütçesi ve 403/429 geri çekilme (circuit breaker) uygulanır.
* **Sıkı Proxy Aralık Kısıtı:** SOAP proxy başına yapılan ardışık istekler arasında **en az 2 saniye** zorunlu bekleme ve 2 dakikada **en fazla 45 istek** tavanı uygulanır; kota dolduğunda istekler kuyruğa alınmaz, reddedilir.
* **Agresif Önbellekleme & Yalnızca Dahili Erişim:** Filo, durak, hat üst verisi ve varış verileri bellek içinde 30 saniyeden 24 saate kadar önbelleğe alınır; genel dış API erişimi kapalıdır.

### 4. İletişim & Koordinasyon
Trafik akışımızla ilgili herhangi bir teknik öneri, soru veya düzenleme talebiniz için lütfen GitHub üzerinden bizimle iletişime geçin:
* **Depo:** [https://github.com/pcislocked/iett-middle](https://github.com/pcislocked/iett-middle)
* **İletişim:** [https://github.com/pcislocked](https://github.com/pcislocked) / GitHub Issues

---

## 🇬🇧 English

This notice clarifies incoming requests directed to IBB / IETT servers (`api.ibb.gov.tr`, `ntcapi.iett.istanbul`) originating directly from `iett-middle` or its authorized SOAP proxy relays (`User-Agent: iett-middle/... (+https://github.com/pcislocked/iett-middle/blob/master/PROXY_NOTICE.md)`).

### 1. What is this service?
`iett-middle` is an open-source, non-commercial public transit API cache and proxy service developed under the Istanbul Metropolitan Municipality [Open Data License](https://data.ibb.gov.tr/license) (CC-BY 4.0). It powers the open-source [IETT PWA](https://github.com/pcislocked/iett-pwa) and [Home Assistant](https://github.com/pcislocked/iett-hacs) integrations for Istanbul commuters.

### 2. Why are requests routed via proxy?
Due to transient inter-datacenter routing issues, European cloud packet drops, or upstream geo-filtering affecting `api.ibb.gov.tr` SOAP endpoints, fallback Turkish residential relays (proxies) are utilized **strictly for SOAP when direct connections fail**, ensuring high availability for public transit riders. Requests to `ntcapi.iett.istanbul` and `iett.istanbul` are never routed through this proxy pool and use direct connections only.

### 3. Server Protection & Strict Rate Limiting
To ensure zero operational impact on IBB / IETT infrastructure:
* **Direct-First Priority:** Direct SOAP connectivity is probed periodically; proxy routing is immediately vacated the moment direct connectivity is healthy.
* **Global Outbound NTCAPI Governor:** Outbound calls to `ntcapi.iett.istanbul` enforce global concurrency caps (max 4 in-flight), minimum request spacing, a rolling-window budget, and automatic 403/429 cooldown circuit breaking.
* **Mandatory Proxy Spacing & Window Cap:** SOAP proxies enforce a mandatory **2.0-second cooldown** and maximum **45 requests per 2-minute rolling window** per gateway.
* **Aggressive In-Memory Caching & Internal-Only Access:** Heavy TTL caching (30 seconds to 24 hours) shields upstream municipal servers from redundant queries, and public external API access is disabled.

### 4. Contact & Inquiries
For operational inquiries, technical coordination, or traffic adjustments:
* **Repository:** [https://github.com/pcislocked/iett-middle](https://github.com/pcislocked/iett-middle)
* **Maintainer:** [https://github.com/pcislocked](https://github.com/pcislocked)
