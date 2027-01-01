> **Kontrollü Dış API & Genel MCP Erişimi / Controlled External API & Public MCP Access:**
> `https://iett.pcislocked.net/v1/*` yalnızca resmi `iett-pwa` uygulaması için aynı-kaynak (same-origin) olarak çalışır. Dış yapay zeka asistanları için hız sınırlı Streamable HTTP MCP uç noktası (`https://iettapi.pcislocked.net/mcp` — rehber: `https://iettapi.pcislocked.net/llms.txt`), düşük hacimli kişisel/topluluk araçları için ise kapsamlı `X-API-Key` REST erişimi sunulur ([PUBLIC_USAGE_POLICY.md](./PUBLIC_USAGE_POLICY.md)). Özel panolar veya yoğun sorgu yükleri için `iett-middle` servisini kendi sunucunuzda barındırın.

# iett-middle

[![CI](https://github.com/pcislocked/iett-middle/actions/workflows/ci.yml/badge.svg)](https://github.com/pcislocked/iett-middle/actions/workflows/ci.yml)
[![Python](https://img.shields.io/badge/python-3.12%2B-blue)](https://www.python.org/)
[![FastAPI](https://img.shields.io/badge/FastAPI-0.141%2B-009688?logo=fastapi)](https://fastapi.tiangolo.com/)
[![Release](https://img.shields.io/github/v/release/pcislocked/iett-middle)](https://github.com/pcislocked/iett-middle/releases/latest)
[![License](https://img.shields.io/badge/license-CC%20BY%204.0-blue)](https://data.ibb.gov.tr/license)

[Türkçe](#türkçe) | [English](#english)

---

## Türkçe

`iett-middle`, İstanbul otobüs ve Metrobüs telemetrisi için geliştirilmiş; belirlenimci, 100 ms altı yanıt süreleri hedefleyen, çift kaynaklı (dual-upstream) ve kalıcı SQLite WAL önbellekli Python/FastAPI arka yüz (backend) servisidir.

Üç depoluk mimarinin arka yüz bileşenidir:
[**iett-middle**](https://github.com/pcislocked/iett-middle) (bu depo) ·
[iett-pwa](https://github.com/pcislocked/iett-pwa) (web uygulaması) ·
[iett-hacs](https://github.com/pcislocked/iett-hacs) (Home Assistant entegrasyonu)

---

### Neden Var? & Tasarım İlkeleri

Bu proje, resmi *Otobüsüm Nerede* uygulamasının en temel operasyonel çıtayı dahi geçememesi nedeniyle başladı; zamanla İstanbul'un parçalı SOAP XML, OAuth2 REST ve şifreli ARAÇ servislerini tek bir temiz sözleşmede toplayan, belirlenimci ve 100 ms altı bir otobüs/Metrobüs telemetri arka yüzüne dönüştü.

Tasarım ilkeleri nettir:

- **Sıfır reklam.**
- **Sıfır kullanıcı takibi (tracking / analytics / üçüncü taraf telemetri).**
- **Kamuya açık belediye ulaşım akışları üzerinden rant elde eden abonelik duvarları (paywall) yok.**
- **"Canlı yapay zeka takibi" adı altında sefer saatlerinden enterpolasyonla uydurulmuş sahte araçlar yok.**

Her uç nokta, gerçekliği gizlemek yerine ham sinyali şeffaf biçimde ayırır: doğrulanmış canlı GPS (`prediction_type: "live"` / **Canlı GPS**), yalnızca tarifeden gelen planlı kalkış (`"scheduled"` / **Tarife**), donmuş veya eski araç bilgisayarı (`last_stop_passed_age_s`, `last_stop_distance_m`) ve kısmi/bozulmuş üst kaynak durumları (`/v1/fleet/meta` `is_full_snapshot`/`stale`, `?envelope=true`, `X-IETT-Fleet-Snapshot`). Hiçbir katman hareket uydurmaz.

**Erişim ve belgeler:** Yapay zeka asistanları için [MCP rehberi](./llms.txt), kişisel araçlar için [kullanım ve anahtar politikası](./PUBLIC_USAGE_POLICY.md), örnek istekler ve kısmi yanıt işleme için [API rehberi](./docs/TRANSIT_API.md), gizlilik ve KVKK için [gizlilik politikası](./docs/PRIVACY_POLICY.md). Home Assistant kullanıcıları için [iett-hacs v2.2.0](https://github.com/pcislocked/iett-hacs) doğrudan üst kaynaklara bağlanır.

---

### Mimari & Öne Çıkan Özellikler (`v0.5.3+`)

- **Çift Üst Kaynaklı Hibrit Dayanıklılık (Dual-Upstream Resilience):**
  - `ntcapi.iett.istanbul` OAuth2 `client_credentials` REST birincil katmanı (doğrudan bağlantı, asla SOAP proxy üzerinden yönlendirilmez).
  - `api.ibb.gov.tr` SOAP servisleri için çoklu HTTP proxy havuzu (`SOAP_PROXY_URLS`), uyarlanabilir yönlendirme ve CA Layer7 ağ geçidinin `HTTP 500 Policy Falsified` yanıtlarını tespit ederek otomatik yük devretme (failover).
  - `arac.iett.gov.tr` görev/plaka çözümleyicisi için dahili `ddddocr` otomatik captcha çözümü, istemci bazlı izole oturum yönetimi (`X-Arac-Session-Key`) ve standart TR plaka normalizasyonu (`34 HO 1900`).
- **3 Kalıcı SQLite WAL Önbelleği (`data/stops.db`, `data/vehicles.db`, `data/routes.db`):**
  - **Squid tarzı 30 gün TTL + sınırsız bayat (stale) yedekleme:** Üst kaynaklar kesilse bile kalıcı disk verisinden kesintisiz yanıt; salt okunur dosya sistemlerinde `/tmp` kullanmadan doğrudan paylaşımlı `:memory:` SQLite yedeğine geçiş.
  - **`data/routes.db`:** `1..N` yeniden numaralandırılmış hat durakları, `DURAK_ID` ve thread-safe $O(1)$ bellek aynaları (`hat_id`, hat adları, `(variant_code, sequence)` son geçilen durak çözümlemesi).
  - **`classify_true_depar`:** Gerçek kısa/farklı depar varyantlarını, ana güzergah (`_D0`) ile birebir aynı durak dizisine sahip etiketlerden ayırır.
  - **`data/vehicles.db`:** Sınırlandırılmış `25.000` kayıtlı bellek içi LRU aynası ile $O(1)$ kapı no ↔ plaka ve ARAÇ hash eşlemesi.
  - **Birleştiren arka plan yazıcıları & boşta damlama ısıtıcısı (`route_trickle_loop`):** SQLite yazma yükünü sıkıştırır ve soğuk hatları düşük hızda önbelleğe alır.
  - **Hız korumalı manuel önbellek yenileme (`POST /v1/{routes,stops}/{id}/cache/refresh`):** Yalnızca PWA aynı-kaynak istemcilerine açıktır; hat ve durak yenilemeleri arasında paylaşımlı `3/dk` patlama (burst), IP başına `20/saat` ve varlık başına `300s` (5 dk) küresel soğuma uygular; `ntcapi` soğuma modundayken `503` + `Retry-After` ile hızlı reddeder.
- **Saf ASGI Ara Katman + Aşamalı NDJSON Akışı:**
  - `BaseHTTPMiddleware` ek yükü olmadan saf ASGI katmanları (SlowAPI hız sınırlayıcı, güvenlik/önbellek başlıkları, iç/dış API erişim denetimi, yalnızca REST CORS).
  - `POST /v1/home/bundle/stream` (`application/x-ndjson`): `iett-pwa` tarafından `<head>` aşamasında erken başlatılabilecek şekilde tasarlanmıştır; ilk `meta` çerçevesini ~15–25 ms içinde gönderir, ardından `stop`, `route`, isteğe bağlı `official` ve `done` çerçevelerini tamamlanma sırasıyla akıtırken tam kanonik sunucu önbelleklerini ısıtır.
  - `GET /v1/fleet/meta`: Filo görüntüsünün tam (`is_full_snapshot`) mı kısmi mi olduğunu, `age_seconds` yaşını ve `stale` bayrağını döndürür.
  - **Tek Satır JSON Gözlemlenebilirlik:** `watchdog_incident` ve `home_bundle_complete` olayları doğrudan `stdout`'a tek satır JSON olarak yazılır; isteğe bağlı Telegram bildirici varsayılan olarak kapalıdır (`ENABLE_TELEGRAM_REPORTER=false`).
- **Hiyerarşik Süreç-İçi GCRA Giden `ntcapi` Düzenleyicisi & 11 Araçlı `/mcp` Sunucusu:**
  - Süreç-içi hiyerarşik alt bütçe uygular: dış API / MCP tavanı (`30` istek / `60s`, `max_concurrency=2`, `burst=1`) süreç geneli `ntcapi` düzenleyicisi (`180` istek / `60s`, `max_concurrency=12`) içinde sınırlandırılır; böylece dış istemciler toplam kapasitenin en fazla `30/180`'ini tüketebilirken PWA trafiği `burst=8` ve `80 ms` GCRA önceliğini korur.
  - Durumsuz Streamable HTTP `/mcp` (`https://iettapi.pcislocked.net/mcp`): `2025-11-25`, `2025-06-18` ve `2025-03-26` protokol sürümlerini ve 11 salt okunur toplu taşıma aracını destekler.

---

### Hızlı Başlangıç (Geliştirme)

```bash
python -m venv .venv
source .venv/bin/activate        # Linux/macOS
# veya: .venv\Scripts\activate   # Windows

pip install -r requirements.txt
pip install -r requirements-dev.txt

uvicorn app.main:app --reload --port 8000
```

- **Swagger UI (`ENABLE_DOCS=true` iken):** [http://localhost:8000/docs](http://localhost:8000/docs)
- **Sistem Durumu:** [http://localhost:8000/health](http://localhost:8000/health)

---

### Yapılandırma (`.env`)

`.env.example` dosyasını `.env` olarak kopyalayın. Aşağıdaki kod varsayılanları `app/config.py` ile birebir uyumludur; dağıtımdaki açık `.env` veya ortam değişkeni tanımları kod varsayılanlarını geçersiz kılar:

| Değişken | Varsayılan | Açıklama |
|---|---|---|
| `IETT_SOAP_BASE` | `https://api.ibb.gov.tr/iett` | İETT SOAP temel URL'si |
| `IETT_REST_BASE` | `https://iett.istanbul` | İETT REST / HTML temel URL'si |
| `TRAFIK_BASE` | `https://tkmservices.ibb.gov.tr/web/api/TrafficData/v1` | İBB trafik veri servisi URL'si |
| `OSRM_BASE` | `https://router.project-osrm.org` | Yürüme/rota hesaplama OSRM temel URL'si |
| `STOP_CACHE_PATH` | `data/stops.db` | Kalıcı SQLite WAL durak önbelleği |
| `VEHICLE_CACHE_PATH` | `data/vehicles.db` | Kalıcı SQLite WAL araç/plaka/hash önbelleği (`25k` LRU) |
| `ROUTE_CACHE_PATH` | `data/routes.db` | Kalıcı SQLite WAL hat kataloğu, varyant ve durak önbelleği |
| `ROUTE_CACHE_TTL_SECONDS` | `2592000` (30 gün) | Kalıcı hat önbelleği yenileme TTL'si |
| `ENABLE_ROUTE_CACHE_TRICKLE` | `true` | Boşta damlama hat önbellek ısıtıcısı |
| `CACHE_MAX_SIZE` | `3000` | Bellek içi TTL önbellek üst sınırı |
| `CACHE_TTL_FLEET` / `CACHE_TTL_ARRIVALS` | `30` / `30` | Filo ve durak varış önbellek süresi (saniye) |
| `CACHE_TTL_ROUTE_BUSES` / `CACHE_STALE_TTL_ROUTE_BUSES` | `15` / `90` | Hat araçları taze / bayat önbellek süresi (saniye) |
| `CACHE_TTL_STOPS` / `CACHE_TTL_SCHEDULE` / `CACHE_TTL_ANNOUNCEMENTS` | `86400` / `3600` / `300` | Durak, sefer saatleri ve duyuru TTL'leri (saniye) |
| `CACHE_FORCE_REFRESH_COOLDOWN_SECONDS` | `300` | Manuel varlık önbellek yenileme küresel soğuma süresi (5 dk) |
| `CACHE_FORCE_REFRESH_IP_HOURLY_MAX` | `20` | Manuel önbellek yenileme için paylaşımlı saatlik IP limiti (paylaşımlı `3/dk` patlama ile) |
| `ROUTE_BUSES_DISTINCT_LIMIT` | `60` | PWA istemcisi başına 5 dk (`300s`) pencerede farklı hat araç sorgu sınırı |
| `NTCAPI_MAX_CONCURRENCY` / `NTCAPI_MIN_INTERVAL` | `12` / `0.08` | Süreç geneli `ntcapi` eşzamanlılık tavanı ve minimum istek aralığı (saniye) |
| `NTCAPI_BURST_SIZE` / `NTCAPI_MAX_PER_WINDOW` | `8` / `180` | PWA GCRA patlama kredisi ve süreç geneli `60s` pencere bütçesi |
| `EXTERNAL_NTCAPI_MAX_CONCURRENCY` / `EXTERNAL_NTCAPI_MAX_PER_WINDOW` | `2` / `30` | Süreç geneli bütçe içinde dış REST / MCP alt tavanı (`burst=1`, en fazla `30/180`) |
| `BUNDLE_MAX_CONCURRENCY` / `BUNDLE_MAX_ACTIVE_STREAMS` | `12` / `16` | Ana sayfa paketi görev eşzamanlılığı ve aktif NDJSON akış tavanı |
| `SOAP_PROXY_URLS` | *(boş)* | Virgüle/boşluğa ayrılmış yedek SOAP HTTP proxy havuzu |
| `IBB_DATA_API_KEY` | *(boş)* | İsteğe bağlı İBB Açık Veri CKAN API anahtarı |
| `ENABLE_EXTERNAL_API_SURFACE` / `EXTERNAL_POLICY_FILE` | `false` / *(boş)* | Kontrollü dış REST API (`X-API-Key`) ve JSON politika dosyası |
| `ENABLE_MCP` / `MCP_REQUIRE_API_KEY_FOR_FOREIGN` | `false` / `false` | Streamable HTTP `/mcp` uç noktası ve TR dışı acil anahtar kilidi (M2) |
| `TRUSTED_PROXY_IPS` / `TRUSTED_PWA_PROXY_IPS` | *(boş)* | Güvenilen ters proxy ve PWA proxy IP/CIDR listeleri |
| `ENABLE_TELEGRAM_REPORTER` | `false` | İsteğe bağlı watchdog Telegram bildiricisi (varsayılan kapalı) |
| `WATCHDOG_FLEET_STALE_SECONDS` | `1800` | Filo bayatlık eşiği (saniye) |
| `ENABLE_DOCS` / `ENABLE_OUTGOING_TRACE` / `PORT` | `false` / `false` / `8000` | OpenAPI dokümanı, giden istek izi ve dinleme portu |

---

### API Uç Noktaları

Dış ağ geçidi (`iettapi.pcislocked.net`) yalnızca izin verilen salt okunur `GET` yolları ile `POST /mcp` ve statik keşif uçlarını açar. Ana sayfa paketi, Metrobüs özeti ve önbellek yenileme uçları aynı-kaynak PWA veya kendi kurulumunuz içindir ([erişim matrisi](./docs/TRANSIT_API.md)).

| Yöntem & Yol | Açıklama |
|---|---|
| `POST /v1/home/bundle/stream` | Aşamalı NDJSON ana sayfa akışı (`meta`, `stop`, `route`, `official`, `done`) |
| `POST /v1/home/bundle` | Tek JSON yanıtında toplu ana sayfa paketi (duraklar, hatlar, yakın duraklar, duyurular, saat) |
| `GET /v1/metrobus/summary?day_type=H` | Tarifeden hesaplanan Metrobüs dönemleri (`H`/`C`/`P`) ve hat bazlı sefer sıklıkları |
| `GET /v1/fleet` | Tüm aktif filo araçları ve izleri (`X-IETT-Fleet-Snapshot: full\|partial`) |
| `GET /v1/fleet/meta` | Hafif filo durumu: `bus_count`, `updated_at`, `is_full_snapshot`, `age_seconds`, `stale` |
| `POST /v1/fleet/refresh` | İsteğe bağlı anlık filo yenileme tetikleyicisi (`202`) |
| `GET /v1/fleet/{kapino}` | Kapı numarasına göre tek aracın canlı konumu ve izi |
| `GET /v1/fleet/{kapino}/detail` | Araç konumu, çözümlenmiş hat bilgisi, sıralı durak listesi ve donanım özeti |
| `GET /v1/arac/suggest?q={q}` | Plaka veya kapı numarasına göre otomatik tamamlama |
| `GET\|POST /v1/arac/session/captcha` | ARAÇ captcha doğrulama görseli ve önerilen OCR yanıtı |
| `POST /v1/arac/session/create` | Captcha yanıtı ile istemci izole ARAÇ oturumu oluşturma |
| `GET /v1/arac/fleet/{kapino}/auto-detail` | Otomatik OCR captcha ile ARAÇ araç profili ve görevleri (`30s` önbellek) |
| `GET /v1/arac/fleet/{kapino}/detail` | Oturum başlıkları ile ARAÇ araç detayları ve görevleri |
| `GET /v1/stops/search?q={name}` | Durak adı veya koduna göre arama |
| `GET /v1/stops/nearby?lat={lat}&lon={lon}` | NTCAPI + bellek içi Haversine uzamsal indeks ile yakındaki duraklar |
| `GET /v1/stops/{dcode}` | Durak adı, yönü ve koordinatları |
| `GET /v1/stops/{dcode}/info` | Durak ilçe/fiziki durumu + `cache_info` metaverisi (3 katmanlı yedekleme) |
| `GET /v1/stops/{dcode}/routes` | Duraktan geçen tüm hat kodları |
| `GET /v1/stops/{dcode}/arrivals` | Canlı/planlı varışlar (`prediction_type`, `route_variant`, `stop_order`, `data_source`, `amenities.bicycle`; isteğe bağlı `?via={dcode2}`) |
| `GET /v1/stops/{dcode}/announcements` | Durak + hat duyuruları (`?envelope=true` ile `degraded` ve `failed_sources`) |
| `POST /v1/stops/{dcode}/cache/refresh` | PWA aynı-kaynak manuel durak önbellek yenileme (`3/dk`, `20/saat` IP, `300s` soğuma) |
| `GET /v1/routes/search?q={name}` | Hat kodu veya adına göre arama |
| `GET /v1/routes/{hat_kodu}` | Hat varyant/yön metaverileri ve `is_true_depar` sınıflandırması |
| `GET /v1/routes/{hat_kodu}/info` | Hat uzunluk/süre/tarife bilgisi + `cache_info` metaverisi |
| `GET /v1/routes/{hat_kodu}/buses` | Hat canlı GPS konumları + son geçilen durak telemetrisi (`last_stop_passed_at`, `last_stop_passed_age_s`, `last_stop_code`, `last_stop_name`, `last_stop_distance_m`) |
| `GET /v1/routes/{hat_kodu}/stops` | `1..N` numaralı, koordinatlı sıralı durak listesi |
| `GET /v1/routes/{hat_kodu}/schedule` | Planlı kalkış saatleri (`?lite=1` ile bugünün yaklaşan kalkış görünümü) |
| `GET /v1/routes/{hat_kodu}/announcements` | Hat bazlı aktif aksama duyuruları |
| `GET /v1/routes/announcements/batch?routes=...` | Çoklu hat için toplu duyuru sorgusu |
| `POST /v1/routes/{hat_kodu}/cache/refresh` | PWA aynı-kaynak manuel hat önbellek yenileme (`3/dk`, `20/saat` IP, `300s` soğuma) |
| `GET /v1/announcements/global` | Önbelleğe alınmış genel sistem duyuruları |
| `GET /v1/announcements/official?page={n}` | Resmi `iett.istanbul` duyuruları (`1sa` TTL, `24sa` stale) |
| `GET /v1/garages` | İETT otobüs garaj konumları (`24sa` önbellek) |
| `GET /v1/traffic/index` / `GET /v1/traffic/segments` | Şehir geneli trafik yoğunluk indeksi ve segment bazlı hız verileri (`30s` önbellek) |
| `GET /v1/time` | Sunucu saati (UTC & İstanbul) |
| `GET /v1/policy` / `GET /llms.txt` | Makine tarafından okunabilir dış kullanım politikası ve ajan erişim rehberi |
| `POST /mcp` | Durumsuz Streamable HTTP MCP sunucusu (11 salt okunur araç) |
| `GET /health` | Sürüm, çalışma süresi, önbellek ve governor telemetrisi |

---

### Test ve Kalite Kapıları

```bash
python -m ruff check app tests
python -m pyright
python -m pytest -q --cov=app --cov-report=term-missing
```

---

### Docker (Production)

```bash
docker compose build middle
docker compose up -d middle
docker compose logs -f middle
```

---

### Lisans & Yasal Bildirim

Bu proje İstanbul Büyükşehir Belediyesi (İBB) / İETT açık verilerini kullanmaktadır.
[İBB Açık Veri Lisansı](https://data.ibb.gov.tr/license) uyarınca:
> **Atıf 4.0 Uluslararası (CC BY 4.0) kapsamında lisanslanan kamu sektörü bilgilerini içerir.**

Gizlilik ve veri işleme politikası:
[Türkçe gizlilik politikası](docs/PRIVACY_POLICY.md) · [English privacy policy](docs/PRIVACY_POLICY.en.md)

---

## English

`iett-middle` is a deterministic, sub-100 ms Python/FastAPI backend for Istanbul bus and Metrobüs telemetry, built with dual-upstream hybrid failover and three persistent SQLite WAL caches.

Backend component of the three-repository stack:
[**iett-middle**](https://github.com/pcislocked/iett-middle) (this repo) ·
[iett-pwa](https://github.com/pcislocked/iett-pwa) (web app) ·
[iett-hacs](https://github.com/pcislocked/iett-hacs) (Home Assistant integration)

---

### Why This Exists & Design Principles

What started because the official *Otobüsüm Nerede* app couldn't clear the lowest operational bar has grown into a deterministic, sub-100 ms Istanbul bus and Metrobüs telemetry backend unifying IETT's fragmented SOAP XML, OAuth2 REST, HTML, and encrypted ARAC services behind one typed contract.

Core design principles:

- **Zero ads.**
- **Zero user tracking (no analytics, no behavioral telemetry, no third-party beacons).**
- **Zero subscription paywalls rent-seeking over public municipal transit feeds.**
- **Zero timetable-interpolated fake vehicles pretending to be "live AI tracking."**

Every endpoint surfaces ground truth instead of fabricating motion: verified live GPS (`prediction_type: "live"` / `Canlı GPS`), scheduled-only trips (`"scheduled"` / `Tarife`), stale or stuck onboard computers (`last_stop_passed_age_s`, `last_stop_distance_m`), and partial or degraded upstream states (`/v1/fleet/meta` `is_full_snapshot`/`stale`, `?envelope=true`, `X-IETT-Fleet-Snapshot`).

**Access & documentation:** See [llms.txt](./llms.txt) for AI assistants, [PUBLIC_USAGE_POLICY.md](./PUBLIC_USAGE_POLICY.md) for scoped API key requests, [docs/TRANSIT_API.md](./docs/TRANSIT_API.md) for request/response contracts and partial-failure handling, [PROXY_NOTICE.md](./PROXY_NOTICE.md) for upstream politeness rules, and [docs/PRIVACY_POLICY.en.md](./docs/PRIVACY_POLICY.en.md) for privacy details. Home Assistant users on [iett-hacs v2.2.0](https://github.com/pcislocked/iett-hacs) connect directly to upstream feeds.

---

### Architecture & Key Capabilities (`v0.5.3+`)

- **Dual-Upstream Hybrid Resilience:**
  - Direct-only `ntcapi.iett.istanbul` OAuth2 `client_credentials` REST primary path (never routed through `SOAP_PROXY_URLS`).
  - `api.ibb.gov.tr` SOAP fallback with multi-proxy pool (`SOAP_PROXY_URLS`), adaptive routing, and CA Layer7 `HTTP 500 Policy Falsified` detection + automatic failover.
  - `arac.iett.gov.tr` mission/plate resolver with built-in `ddddocr` captcha solving, client-isolated sessions (`X-Arac-Session-Key`), and canonical TR plate normalization (`34 HO 1900`).
- **3 Persistent SQLite WAL Caches (`data/stops.db`, `data/vehicles.db`, `data/routes.db`):**
  - **Squid-style 30-day TTL + unbounded stale fallback:** Serves persistent disk snapshots seamlessly across upstream outages and restarts, with automatic shared `:memory:` SQLite fallback on read-only filesystems (never writes to `/tmp`).
  - **`data/routes.db`:** `1..N` renumbered route stops, `DURAK_ID` indexing, and thread-safe $O(1)$ RAM mirrors (`hat_id`, route names, and `(variant_code, sequence)` last-passed-stop resolution).
  - **`classify_true_depar`:** Distinguishes genuine short-turn or divergent depar variants from `_D0`-identical stop sequences.
  - **`data/vehicles.db`:** Bounded `25,000`-entry in-memory LRU mirror for $O(1)$ door number ↔ license plate and ARAC hash lookups.
  - **Coalescing background writers & idle trickle route warmer (`route_trickle_loop`):** Minimizes SQLite write amplification while gradually warming cold routes at low background cadence.
  - **Rate-guarded manual cache refresh (`POST /v1/{routes,stops}/{id}/cache/refresh`):** Same-origin PWA only; enforces a shared `3/min` burst across route and stop refreshes, `20/hour` per IP, and a `300s` (5-minute) global per-entity cooldown, fast-failing with `503` + `Retry-After` during upstream governor cooldown.
- **Pure ASGI Middleware & Progressive NDJSON Streaming:**
  - Zero-`BaseHTTPMiddleware` pure ASGI stack (SlowAPI limiter, security/cache headers, internal/external API access control, REST-only CORS) so streaming responses flush without buffering overhead.
  - `POST /v1/home/bundle/stream` (`application/x-ndjson`): Designed to be primed early from `<head>` by `iett-pwa`; emits `meta` in ~15–25 ms and streams `stop`, `route`, optional `official`, and `done` frames in completion order while warming full canonical server caches.
  - `GET /v1/fleet/meta`: Exposes snapshot completeness (`is_full_snapshot`), `age_seconds`, and `stale` status aligned with watchdog thresholds.
  - **Single-Line JSON Observability:** Emits structured single-line JSON `watchdog_incident` and `home_bundle_complete` logs to stdout; optional Telegram alerting is strictly opt-in (`ENABLE_TELEGRAM_REPORTER=false` by default).
- **Hierarchical Process-Local GCRA Outbound `ntcapi` Governor & 11-Tool Streamable HTTP `/mcp` Server:**
  - Enforces a process-local hierarchical sub-budget: the external/MCP cap (`30` req / `60s`, `max_concurrency=2`, `burst=1`) is nested inside the process-wide `ntcapi` governor (`180` req / `60s`, `max_concurrency=12`), capping external callers at `30/180` of total capacity while PWA traffic retains `burst=8` and `80 ms` GCRA priority.
  - Stateless 11-tool Streamable HTTP `/mcp` server (`https://iettapi.pcislocked.net/mcp`, protocol revisions `2025-11-25`, `2025-06-18`, `2025-03-26`) paired with zero-upstream static discovery (`/llms.txt`, `/v1/policy`).

---

### Quick Start (Development)

```bash
python -m venv .venv
source .venv/bin/activate        # Linux/macOS
# or: .venv\Scripts\activate     # Windows

pip install -r requirements.txt
pip install -r requirements-dev.txt

uvicorn app.main:app --reload --port 8000
```

- **Swagger UI (when `ENABLE_DOCS=true`):** [http://localhost:8000/docs](http://localhost:8000/docs)
- **Health Telemetry:** [http://localhost:8000/health](http://localhost:8000/health)

---

### Configuration (`.env`)

Copy `.env.example` to `.env` and adjust as needed. Code defaults below match `app/config.py` and `.env.example`; explicit `.env` or deployment environment overrides always take precedence over code defaults (keep secrets and `EXTERNAL_POLICY_FILE` outside Git; see [`external_policy.example.json`](./external_policy.example.json) and [`deploy/api-proxy/README.md`](./deploy/api-proxy/README.md)):

| Variable | Default | Description |
|---|---|---|
| `IETT_SOAP_BASE` | `https://api.ibb.gov.tr/iett` | IETT SOAP upstream base URL |
| `IETT_REST_BASE` | `https://iett.istanbul` | IETT REST / HTML upstream base URL |
| `TRAFIK_BASE` | `https://tkmservices.ibb.gov.tr/web/api/TrafficData/v1` | IBB traffic data service URL |
| `OSRM_BASE` | `https://router.project-osrm.org` | OSRM routing base URL |
| `STOP_CACHE_PATH` | `data/stops.db` | Persistent SQLite WAL stop cache |
| `VEHICLE_CACHE_PATH` | `data/vehicles.db` | Persistent SQLite WAL vehicle/plate/hash cache (`25k` LRU) |
| `ROUTE_CACHE_PATH` | `data/routes.db` | Persistent SQLite WAL route catalog, variant & stop cache |
| `ROUTE_CACHE_TTL_SECONDS` | `2592000` (30d) | Persistent route cache refresh TTL |
| `ENABLE_ROUTE_CACHE_TRICKLE` | `true` | Idle background trickle route cache warmer |
| `CACHE_MAX_SIZE` | `3000` | In-memory TTL cache max entries |
| `CACHE_TTL_FLEET` / `CACHE_TTL_ARRIVALS` | `30` / `30` | Fleet and stop arrival TTL (seconds) |
| `CACHE_TTL_ROUTE_BUSES` / `CACHE_STALE_TTL_ROUTE_BUSES` | `15` / `90` | Route vehicles fresh / stale TTL (seconds) |
| `CACHE_TTL_STOPS` / `CACHE_TTL_SCHEDULE` / `CACHE_TTL_ANNOUNCEMENTS` | `86400` / `3600` / `300` | Stop, timetable, and notice TTLs (seconds) |
| `CACHE_FORCE_REFRESH_COOLDOWN_SECONDS` | `300` | Global per-entity manual cache refresh cooldown (5 min) |
| `CACHE_FORCE_REFRESH_IP_HOURLY_MAX` | `20` | Shared per-IP hourly cap for manual cache refresh (with shared `3/min` burst) |
| `ROUTE_BUSES_DISTINCT_LIMIT` | `60` | Per-client distinct route bus lookup cap per 5-min (`300s`) window |
| `NTCAPI_MAX_CONCURRENCY` / `NTCAPI_MIN_INTERVAL` | `12` / `0.08` | Process-wide `ntcapi` concurrency ceiling and minimum spacing (seconds) |
| `NTCAPI_BURST_SIZE` / `NTCAPI_MAX_PER_WINDOW` | `8` / `180` | PWA GCRA burst credit and process-wide `60s` window budget |
| `EXTERNAL_NTCAPI_MAX_CONCURRENCY` / `EXTERNAL_NTCAPI_MAX_PER_WINDOW` | `2` / `30` | Nested external REST / MCP sub-budget within the process-wide governor (`burst=1`, max `30/180`) |
| `BUNDLE_MAX_CONCURRENCY` / `BUNDLE_MAX_ACTIVE_STREAMS` | `12` / `16` | Home bundle task concurrency and active NDJSON stream cap |
| `SOAP_PROXY_URLS` | *(empty)* | Comma/whitespace-separated SOAP HTTP proxy pool |
| `IBB_DATA_API_KEY` | *(empty)* | Optional IBB Open Data CKAN API key |
| `ENABLE_EXTERNAL_API_SURFACE` / `EXTERNAL_POLICY_FILE` | `false` / *(empty)* | Controlled external REST API (`X-API-Key`) and JSON policy file |
| `ENABLE_MCP` / `MCP_REQUIRE_API_KEY_FOR_FOREIGN` | `false` / `false` | Streamable HTTP `/mcp` server and M2 foreign API-key emergency switch |
| `TRUSTED_PROXY_IPS` / `TRUSTED_PWA_PROXY_IPS` | *(empty)* | Trusted reverse-proxy and PWA proxy IP/CIDR allowlists |
| `ENABLE_TELEGRAM_REPORTER` | `false` | Opt-in watchdog Telegram reporter (disabled by default) |
| `WATCHDOG_FLEET_STALE_SECONDS` | `1800` | Fleet staleness threshold (seconds) |
| `ENABLE_DOCS` / `ENABLE_OUTGOING_TRACE` / `PORT` | `false` / `false` / `8000` | OpenAPI docs toggle, outbound request trace, and listen port |

---

### API Endpoints

The hosted external gateway (`iettapi.pcislocked.net`) admits only approved read-only `GET` paths, `POST /mcp`, and static discovery endpoints. Home bundles, Metrobüs summary, and manual cache refresh are same-origin PWA or self-hosted endpoints ([access boundaries](./docs/TRANSIT_API.md)).

| Method & Path | Description |
|---|---|
| `POST /v1/home/bundle/stream` | Progressive NDJSON Home stream (`meta`, `stop`, `route`, `official`, `done`) |
| `POST /v1/home/bundle` | Single-JSON aggregated Home payload (stops, routes, nearby, notices, server time) |
| `GET /v1/metrobus/summary?day_type=H` | Scheduled Metrobüs corridor regimes (`H`/`C`/`P`) and per-line frequencies |
| `GET /v1/fleet` | Full active bus fleet + trails (`X-IETT-Fleet-Snapshot: full\|partial`) |
| `GET /v1/fleet/meta` | Lightweight fleet state: `bus_count`, `updated_at`, `is_full_snapshot`, `age_seconds`, `stale` |
| `POST /v1/fleet/refresh` | Trigger on-demand fleet snapshot refresh (`202`) |
| `GET /v1/fleet/{kapino}` | Single bus live position and recent trail by door number |
| `GET /v1/fleet/{kapino}/detail` | Aggregated bus position, resolved route, ordered stops, and vehicle specs |
| `GET /v1/arac/suggest?q={q}` | Autocomplete suggestions by license plate or door number |
| `GET\|POST /v1/arac/session/captcha` | Fetch ARAC captcha image and OCR-suggested solution |
| `POST /v1/arac/session/create` | Create client-isolated ARAC session from captcha response |
| `GET /v1/arac/fleet/{kapino}/auto-detail` | Automated OCR captcha ARAC vehicle profile and missions (`30s` cache) |
| `GET /v1/arac/fleet/{kapino}/detail` | Session-authenticated ARAC vehicle profile and missions |
| `GET /v1/stops/search?q={name}` | Search stops by name or code |
| `GET /v1/stops/nearby?lat={lat}&lon={lon}` | Nearby stops via NTCAPI + in-memory Haversine spatial index |
| `GET /v1/stops/{dcode}` | Stop name, direction, and coordinates |
| `GET /v1/stops/{dcode}/info` | Stop district/physical metadata + `cache_info` (3-tier fallback) |
| `GET /v1/stops/{dcode}/routes` | All route codes serving the stop |
| `GET /v1/stops/{dcode}/arrivals` | Live/scheduled arrivals (`prediction_type`, `route_variant`, `stop_order`, `data_source`, `amenities.bicycle`; optional `?via={dcode2}`) |
| `GET /v1/stops/{dcode}/announcements` | Combined stop + route notices (`?envelope=true` returns `degraded` & `failed_sources`) |
| `POST /v1/stops/{dcode}/cache/refresh` | Same-origin PWA manual stop cache refresh (`3/min`, `20/hr` IP, `300s` cooldown) |
| `GET /v1/routes/search?q={name}` | Search routes by code or name |
| `GET /v1/routes/{hat_kodu}` | Route variant/direction metadata and `is_true_depar` classification |
| `GET /v1/routes/{hat_kodu}/info` | Official route length/duration/tariff info + `cache_info` |
| `GET /v1/routes/{hat_kodu}/buses` | Live route GPS positions + last-passed-stop telemetry (`last_stop_passed_at`, `last_stop_passed_age_s`, `last_stop_code`, `last_stop_name`, `last_stop_distance_m`) |
| `GET /v1/routes/{hat_kodu}/stops` | `1..N` renumbered ordered stop list with coordinates |
| `GET /v1/routes/{hat_kodu}/schedule` | Planned departures (`?lite=1` projects today's upcoming departures) |
| `GET /v1/routes/{hat_kodu}/announcements` | Active route disruption notices |
| `GET /v1/routes/announcements/batch?routes=...` | Batch route announcements lookup |
| `POST /v1/routes/{hat_kodu}/cache/refresh` | Same-origin PWA manual route cache refresh (`3/min`, `20/hr` IP, `300s` cooldown) |
| `GET /v1/announcements/global` | Cached global system notices |
| `GET /v1/announcements/official?page={n}` | Official `iett.istanbul` notices (`1h` TTL, `24h` stale) |
| `GET /v1/garages` | IETT bus garage locations (`24h` cache) |
| `GET /v1/traffic/index` / `GET /v1/traffic/segments` | Citywide congestion index and per-segment live traffic speeds (`30s` cache) |
| `GET /v1/time` | Server clock (UTC & Istanbul) |
| `GET /v1/policy` / `GET /llms.txt` | Machine-readable external usage policy and agent access guide |
| `POST /mcp` | Stateless Streamable HTTP MCP server (11 read-only tools) |
| `GET /health` | Version, uptime, cache, and outbound governor telemetry |

---

### Tests & Quality Gates

```bash
python -m ruff check app tests
python -m pyright
python -m pytest -q --cov=app --cov-report=term-missing
```

---

### Docker (Production)

```bash
docker compose build middle
docker compose up -d middle
docker compose logs -f middle
```

---

### License & Legal

Under the [IBB Open Data License](https://data.ibb.gov.tr/license):
> **Contains public sector information licensed under CC BY 4.0.**

Full Data & Privacy Policy:
[English privacy policy](docs/PRIVACY_POLICY.en.md) · [Türkçe gizlilik politikası](docs/PRIVACY_POLICY.md)
