> **ℹ️ Kontrollü Dış API & Genel MCP Erişimi:**
> `https://iett.pcislocked.net/v1/*` yalnızca resmi `iett-pwa` uygulaması için aynı-kaynak (same-origin) olarak çalışır. Dış yapay zeka asistanları için hız sınırlı Streamable HTTP MCP uç noktası (`https://iettapi.pcislocked.net/mcp` — rehber: `https://iettapi.pcislocked.net/llms.txt`), düşük hacimli topluluk/kişisel uygulamalar için ise kapsamlı `X-API-Key` REST erişimi sunulmaktadır ([PUBLIC_USAGE_POLICY.txt](./PUBLIC_USAGE_POLICY.txt)). Özel panolar veya yoğun sorgu yükleri için `iett-middle` reposunu kendi sunucunuzda self-host etmeniz önerilir.

# iett-middle

[![CI](https://github.com/pcislocked/iett-middle/actions/workflows/ci.yml/badge.svg)](https://github.com/pcislocked/iett-middle/actions/workflows/ci.yml)
[![Python](https://img.shields.io/badge/python-3.12%2B-blue)](https://www.python.org/)
[![FastAPI](https://img.shields.io/badge/FastAPI-0.141-009688?logo=fastapi)](https://fastapi.tiangolo.com/)
[![Release](https://img.shields.io/github/v/release/pcislocked/iett-middle)](https://github.com/pcislocked/iett-middle/releases/latest)
[![License](https://img.shields.io/badge/license-CC%20BY%204.0-blue)](https://data.ibb.gov.tr/license)

[🇹🇷 Türkçe (Turkish)](#-türkçe) | [🇬🇧 English](#-english)

---

## 🇹🇷 Türkçe

`iett-middle`, İstanbul İETT toplu taşıma API'leri, Mobiett mobil altyapısı, `arac.iett.gov.tr` şifreli servisleri ve İBB açık veri kaynakları için geliştirilmiş **akıllı önbelleğe (TTL caching) ve otomatik yedekleme (fallback) mekanizmalarına sahip REST API proxy servisidir.**

[İETT](https://iett.istanbul), İstanbul'un belediye otobüs işletmecisidir. Ham altyapısı SOAP XML, belgelenmemiş HTML kazıma ve resmi Mobiett uygulamasından (`ntcapi.iett.istanbul`) gelen JSON uç noktalarının karmaşık bir bileşimidir. `iett-middle`, tüm bu karmaşık veri kaynaklarını temiz, tip garantili, sürümlendirilmiş REST + JSON formatına dönüştürür ve bellek içi TTL önbellekleme uygulayarak sunucu yükünü ve yanıt sürelerini optimize eder.

Üç depoluk projenin arka yüz (backend) bileşenidir:
[**iett-middle**](https://github.com/pcislocked/iett-middle) (bu depo) ·
[iett-pwa](https://github.com/pcislocked/iett-pwa) (web uygulaması) ·
[iett-hacs](https://github.com/pcislocked/iett-hacs) (Home Assistant entegrasyonu)

---

### 🌟 Öne Çıkan Özellikler

**Hangi erişim yolunu seçmeliyim?** Yapay zekâ asistanları için [MCP rehberini](./llms.txt), kişisel araçlar için [anahtar başvuru koşullarını](./PUBLIC_USAGE_POLICY.txt), kendi kurulumunuz veya PWA geliştirmesi için [örnek istekleri ve yanıt alanlarını](./docs/TRANSIT_API.md) kullanın. Home Assistant için [iett-hacs v2.1](https://github.com/pcislocked/iett-hacs) veriyi doğrudan kaynaklardan alır.

Veri işleme, yerel PWA kayıtları, sunucu güvenlik logları ve KVKK başvuruları için [gizlilik politikasını](./docs/PRIVACY_POLICY.md) okuyun.

İBB açık verilerinin lisansı değişmez. Ücretsiz erişimi sürdürebilmek için barındırdığımız serviste yoğun sorguların ve hatalı tekrar döngülerinin İETT tarafında hız sınırına veya IP engeline yol açmasını önlüyoruz. `X-API-Key` her uygulamanın kapsamını ve kotasını ayrı yönetmemizi sağlar. Böylece bir istemcideki hata diğer geliştiricilerin ve yolcuların erişimini kesmez.

- **🔀 Tek İstekte Çoklu Veri Konsolidasyonu (API Data Aggregator):**
  İETT SOAP servisleri, Mobiett JSON altyapısı ve `arac.iett.gov.tr` şifreli API'lerindeki parçalı verileri arka planda harmanlayarak ön yüze **tek bir HTTP yanıtında** (ör: `/v1/fleet/{kapino}/detail` ile anlık konum, hat bilgisi, sıralı durak listesi ve araç teknik donanımı) sunar. Mobil cihazların ardışık onlarca ağ isteği yapmasını (N+1 problemi) ve hücresel veri gecikmelerini engeller.
- Filo ve durak varışları 30 saniye, hat araçları 15 saniye, sefer saatleri 1 saat, duyurular 5 dakika süreyle önbellekte tutulur. Erişim kesilirse hat araçları için 90 saniyelik eski veri süresi uygulanır.
- **🔄 Otomatik Mobiett & SOAP Fallback (Failover):** İBB açık verilerindeki SOAP kısıtlamalarını ve veri karartmalarını aşmak için arka planda Mobiett JSON servisleri, SOAP XML ve BeautifulSoup HTML kazıma altyapıları arasında otomatik veri birleştirme ve kesintisiz geçiş.
- **🔒 ARAÇ Oturum & Otomatik Captcha Çözücü (`arac.iett.gov.tr`):** Dahili `ddddocr` OCR modeli ile otomatik captcha yanıtı üretme, istemci bazlı izole oturum yönetimi (`X-Arac-Session-Key`), manuel captcha doğrulaması ve `server_time` / `cached` zaman damgası metaverisi.
- **📍 Canlı & Bellek İçi Yakın Durak İndeksi (Haversine & NTCAPI Failover):** NTCAPI `mainGetBusStopNearby` canlı servisi ve sunucu başlangıcında yüklenen bellek içi Haversine mekansal indeksi sayesinde kullanıcının koordinatına en yakın durakları milisaniyeler içinde hesaplama (`GET /v1/stops/nearby`).
- **💾 Sunucu Tabanlı Kalıcı Durak Önbelleği (Persistent SQLite Stop Cache):** SQLite WAL tabanlı `data/stops.db` kalıcı önbelleği ve Squid mantığıyla çalışan araya girme kancaları (ingestion hooks); arama, yakın duraklar, hat durakları ve detay uç noktalarından öğrenilen tüm durakları non-destructive `COALESCE` ile kalıcı hafızaya kaydeder ve sunucu yeniden başlatılsa dahi 0ms içinde ayağa kaldırır.
- **🪪 Standart TR Plaka Normalizasyonu:** Tüm SOAP, NTCAPI, ARAÇ ve SQLite katmanlarında plakaları standart `34 HO 1900` formatına dönüştürme ve boşluk/tire bağımsız $O(1)$ sorgulama.
- **🛡️ Güvenlik & Rate Limiting:** SlowAPI ile genel (`120/dk`) ve uç nokta bazlı hız sınırlaması, sıkı parametre doğrulaması, hata kalkanı (error shielding) ve ASP.NET iç hata sızıntılarını engelleme.
- **📊 Canlı Sistem Durumu & Metrikler:** `/health` uç noktası üzerinden uygulama sürümü (`version`), sistem çalışma süresi (`uptime`) ve bellek önbellek istatistikleri sunumu.

---

### 🚀 Hızlı Başlangıç (Geliştirme)

```bash
python -m venv .venv
.venv\Scripts\activate        # Windows
# veya: source .venv/bin/activate  (Linux/macOS)

pip install -r requirements.txt
pip install -r requirements-dev.txt

uvicorn app.main:app --reload --port 8000
```

- **Swagger UI API Dokümanı:** [http://localhost:8000/docs](http://localhost:8000/docs)
- **ReDoc Dokümanı:** [http://localhost:8000/redoc](http://localhost:8000/redoc)
- **Sistem Durumu:** [http://localhost:8000/health](http://localhost:8000/health)

---

### ⚙️ Yapılandırma (`.env`)

`.env.example` dosyasını `.env` olarak kopyalayın ve gerektiği gibi düzenleyin:

| Değişken | Örnek | Açıklama |
|---|---|---|
| `IETT_SOAP_BASE` | `https://api.ibb.gov.tr/iett` | İETT SOAP temel URL'si |
| `IETT_REST_BASE` | `https://iett.istanbul` | İETT REST temel URL'si |
| `NTCAPI_CLIENT_ID` | özel | Mobiett OAuth2 istemci kimliği |
| `NTCAPI_CLIENT_SECRET` | özel | Mobiett OAuth2 istemci sırrı |
| `STOP_CACHE_PATH` | `data/stops.db` | Kalıcı SQLite durak önbellek dosyası |
| `VEHICLE_CACHE_PATH` | `data/vehicles.db` | Kalıcı SQLite araç/plaka önbellek dosyası |
| `CACHE_TTL_FLEET` | `30` | Filo önbellek süresi (saniye) |
| `CACHE_TTL_ARRIVALS` | `30` | Varış süreleri önbellek süresi (saniye) |
| `CACHE_TTL_ROUTE_BUSES` | `15` | Hat araçlarının önbellek süresi (saniye) |
| `CACHE_STALE_TTL_ROUTE_BUSES` | `90` | Hat araçları için eski veri süresi (saniye) |
| `CACHE_STALE_TTL` | `60` | Stale önbellek geçerlilik süresi (saniye) |
| `FLEET_POLL_INTERVAL` | `30` | Arka plan filo yenileme aralığı (saniye) |
| `SOAP_PROXY_URLS` | *(boş)* | Virgüle ayrılmış yedek HTTP proxy havuzu |
| `IBB_DATA_API_KEY` | *(boş)* | Opsiyonel İBB Açık Veri CKAN API anahtarı |
| `ENABLE_EXTERNAL_API_SURFACE` | `false` | Kontrollü dış REST API (`X-API-Key`) ve keşif uç noktalarını (`/llms.txt`, `/v1/policy`) açar |
| `ENABLE_MCP` | `false` | Durumsuz Streamable HTTP `/mcp` uç noktasını açar. Varsayılan protokol `2025-11-25`. |
| `EXTERNAL_POLICY_FILE` | *(boş)* | Başlangıçta yüklenen özel API anahtarı/politika JSON dosyası (`external_policy.example.json` şemasına bakın) |
| `TRUSTED_PROXY_IPS` | *(boş)* | İletilen IP/ülke başlıklarına güvenilen proxy CIDR/IP listesi |
| `TRUSTED_PWA_PROXY_IPS` | *(boş)* | `X-IETT-Internal-Token` sunmasına izin verilen PWA proxy IP/CIDR listesi |
| `MCP_REQUIRE_API_KEY_FOR_FOREIGN` | `false` | Acil durum anahtarı (M2): TR dışı `/mcp` istekleri için `X-API-Key` zorunlu kılar |
| `ENABLE_OUTGOING_TRACE` | `false` | Ayrıntılı giden istek izleme logları |
| `PORT` | `8000` | Dinleme portu |

---

### 📡 Temel API Uç Noktaları

Aşağıdaki liste uygulamanın sunduğu uçları gösterir. Dış ağ geçidi bunların yalnızca bir bölümüne izin verir. Ana sayfa paketi ve Metrobüs özeti PWA ile kendi kurulumunuz içindir. [Erişim tablosu ve kısmi yanıtların işlenmesi](./docs/TRANSIT_API.md).

```
POST /v1/home/bundle                           duraklar, hatlar, yakın duraklar, duyurular ve sunucu saati
GET  /v1/metrobus/summary?day_type=H           tarifeden hesaplanan dönemler ve hat bazında sefer sıklıkları
GET  /v1/fleet                                 tüm aktif otobüsler (~7k kayıt, 30s önbellek)
GET  /v1/fleet/meta                            hafif filo durumu: otobüs sayısı + son güncelleme zamanı
POST /v1/fleet/refresh                        filo verilerini anında yeniden çekmeyi tetikle
GET  /v1/fleet/{kapino}                        kapı numarasına göre tek otobüsün konumu ve izi
GET  /v1/fleet/{kapino}/detail                 kapı numarasına göre tek otobüs, çözümlenmiş hat kodu ve durak listesi

GET  /v1/arac/suggest?q={q}                    plaka veya kapı numarasına göre otomatik tamamlama önerileri
GET|POST /v1/arac/session/captcha              captcha doğrulama görseli ve önerilen OCR yanıtı al
POST /v1/arac/session/create                   captcha cevabından ARAÇ oturumu oluştur
GET  /v1/arac/fleet/{kapino}/auto-detail       otomatik OCR captcha ile ARAÇ araç profili ve görevleri (30s önbellek)
GET  /v1/arac/fleet/{kapino}/detail            ARAÇ otobüs detayları, görevleri ve özellikleri (oturum başlıkları gerektirir)

GET  /v1/stops/search?q={name}                 durak arama
GET  /v1/stops/nearby?lat={lat}&lon={lon}      yakındaki duraklar (konum araması, limit 5-1000)
GET  /v1/stops/{dcode}                         durak adı ve koordinatları
GET  /v1/stops/{dcode}/info                    durak ilçe ve fiziki durum bilgileri
GET  /v1/stops/{dcode}/routes                  duraktan geçen tüm hat kodları
GET  /v1/stops/{dcode}/arrivals                bir duraktaki canlı tahmini varışlar (30s önbellek)
GET  /v1/stops/{dcode}/arrivals?via={dcode2}   dcode2 durağından da geçen otobüslere göre filtrelenmiş varışlar
GET  /v1/stops/{dcode}/announcements           durak bazlı ve hattan gelen aktif duyuruların birleşimi

GET  /v1/routes/search?q={name}                hat arama (örn: 14M)
GET  /v1/routes/{hat_kodu}                     hat varyant ve yön metaverileri
GET  /v1/routes/{hat_kodu}/info                hat resmi uzunluk/süre/tarife bilgisi (24sa önbellek)
GET  /v1/routes/{hat_kodu}/buses               bir hattaki otobüslerin canlı GPS konumları (15s önbellek)
GET  /v1/routes/{hat_kodu}/stops               koordinatlarla birlikte sıralı durak listesi
GET  /v1/routes/{hat_kodu}/schedule            planlanan kalkış saatleri (1sa önbellek)
GET  /v1/routes/{hat_kodu}/announcements       aktif aksama duyuruları
GET  /v1/routes/announcements/batch?routes=... birden fazla hat için toplu duyuru sorgusu

GET  /v1/announcements/global                  önbelleğe alınmış genel sistem duyuruları
GET  /v1/announcements/official?page={n}       iett.istanbul/tr/Announcement resmi duyuruları (1sa önbellek, 24sa stale)
GET  /v1/garages                               tüm İETT otobüs garaj konumları (24sa önbellek)
GET  /v1/traffic/index                         şehir geneli trafik yoğunluk % indeksi (30s önbellek)
GET  /v1/traffic/segments                      yol segment bazlı canlı hız ve yoğunluk verileri (30s önbellek)
GET  /v1/time                                  TÜBİTAK NTP senkronlu sunucu saati
GET  /v1/policy                                makine tarafından okunabilir dış kullanım ve limit politikası
GET  /llms.txt                                 yapay zeka ajanları ve geliştiriciler için erişim rehberi
POST /mcp                                      hız sınırlı, durumsuz Streamable HTTP MCP (11 salt okunur araç)
GET  /health                                   sürüm, çalışma süresi + önbellek istatistikleri
```

---

### 🧪 Testleri Çalıştırma

```bash
# Tek başına klonlanan repoda (.venv\Scripts\python.exe) veya workspace üst dizininde (..\.venv\Scripts\python.exe):
python -m pytest --cov=app --cov-report=term-missing
ruff check app tests                           # Linter denetimi
pyright                                        # Statik tip denetimi
```

---

### 📦 Docker (Production)

```bash
docker compose build middle
docker compose up -d middle
docker compose logs -f middle
```

---

### ⚖️ Lisans & Legal

Bu proje İstanbul Büyükşehir Belediyesi'nden (İBB) alınan verileri kullanmaktadır.  
[İBB Açık Veri Lisansı](https://data.ibb.gov.tr/license) uyarınca:  
> **Atıf 4.0 Uluslararası (CC BY 4.0) kapsamında lisanslanan kamu sektörü bilgilerini içerir.**

Detaylı KVKK ve veri işleme politikası için:  
[Türkçe gizlilik politikası](docs/PRIVACY_POLICY.md) · [English privacy policy](docs/PRIVACY_POLICY.en.md)

---

## 🇬🇧 English

`iett-middle` is a high-performance Python/FastAPI backend proxy service engineered with smart in-memory TTL caching and automatic multi-provider fallback mechanisms for Istanbul public bus transit APIs (IETT), Mobiett mobile endpoints, `arac.iett.gov.tr` encrypted services, and IBB Open Data channels.

[IETT](https://iett.istanbul) is Istanbul's municipal bus operator. Their raw API ecosystem is a chaotic mix of legacy SOAP XML, undocumented HTML parsing, and mobile JSON endpoints from the official Mobiett application (`ntcapi.iett.istanbul`). `iett-middle` normalizes all of them into a clean, strictly typed, versioned REST + JSON architecture with in-memory TTL caching to shield upstream servers and deliver sub-millisecond response times to the frontend.

Backend component of a three-repository stack:
[**iett-middle**](https://github.com/pcislocked/iett-middle) (this repo) ·
[iett-pwa](https://github.com/pcislocked/iett-pwa) (web app) ·
[iett-hacs](https://github.com/pcislocked/iett-hacs) (Home Assistant integration)

---

### 🌟 Key Features

Use the [transit API guide](./docs/TRANSIT_API.md) to choose between the 11 read-only MCP tools, scoped REST, and PWA endpoints. It covers Home bundle limits, partial responses, scheduled Metrobüs frequency and data freshness. [Home Assistant v2.1](https://github.com/pcislocked/iett-hacs) connects directly to upstream services.

The open data license is unchanged. Free scoped keys let us limit each application's traffic independently. Unbounded retries can trigger upstream throttling or IP blocks affecting commuters and other community tools. See the [usage policy and key request process](./PUBLIC_USAGE_POLICY.txt).

See the [privacy policy](./docs/PRIVACY_POLICY.md) for browser data, server security logs, retention and data-subject requests.

- **🔀 Unified Data Aggregation (API Aggregator):**
  Harmonizes fragmented data from IETT SOAP services, Mobiett JSON endpoints, and `arac.iett.gov.tr` APIs into a **single HTTP payload** (e.g. `/v1/fleet/{kapino}/detail` combining live position, resolved route, ordered stop list, and vehicle specs). Completely eliminates mobile N+1 request waterfalls and network latency.
- Fleet and arrival estimates are cached for 30 seconds, route vehicles for 15 seconds, timetables for one hour and notices for five minutes. Route vehicles have a separate 90-second stale setting.
- **🔄 Automatic Mobiett & SOAP Failover:** Merges Mobiett JSON endpoints, SOAP XML APIs, and BeautifulSoup HTML parsers in real-time to bypass municipal public API restrictions.
- **🔒 ARAC Session & Captcha Engine (`arac.iett.gov.tr`):** Built-in `ddddocr` OCR engine for automated captcha solving, client-isolated session authentication (`X-Arac-Session-Key`), and manual captcha verification endpoints.
- **📍 Live & In-Memory Spatial Nearby Stop Index (Haversine & NTCAPI Failover):** Live NTCAPI `mainGetBusStopNearby` lookup with sub-millisecond in-memory Haversine distance calculations and graceful fallback (`GET /v1/stops/nearby`).
- **💾 Server-Side Persistent Stop Cache (SQLite WAL):** Robust `data/stops.db` SQLite WAL persistent store with Squid-style ingestion hooks that non-destructively capture and accumulate stops from search, nearby queries, route stops, and stop info endpoints, bootstrapping in 0ms across restarts.
- **🛡️ Security & Error Shielding:** Rate-limiting via SlowAPI, sanitizing raw ASP.NET HTML stack traces, preventing internal leakage.
- **📊 Health & Monitoring Metrics:** Live server metrics and uptime stats via `/health`.

---

### 🚀 Quick Start (Development)

```bash
python -m venv .venv
source .venv/bin/activate        # Linux/macOS
# or: .venv\Scripts\activate      # Windows

pip install -r requirements.txt
pip install -r requirements-dev.txt

uvicorn app.main:app --reload --port 8000
```

- **Swagger UI API Docs:** [http://localhost:8000/docs](http://localhost:8000/docs)
- **ReDoc Docs:** [http://localhost:8000/redoc](http://localhost:8000/redoc)
- **Health Metrics:** [http://localhost:8000/health](http://localhost:8000/health)

---

### ⚙️ Configuration (`.env`)

Copy `.env.example` to `.env` and adjust as needed (`CACHE_TTL_FLEET=30`, `CACHE_TTL_ARRIVALS=30`, `CACHE_TTL_ROUTE_BUSES=15`, `STOP_CACHE_PATH=data/stops.db`, `VEHICLE_CACHE_PATH=data/vehicles.db`, optional `SOAP_PROXY_URLS`, `IBB_DATA_API_KEY`, `PORT=8000`). Keep credentials outside Git.

For optional controlled external access and Streamable HTTP MCP (`/mcp`, `/llms.txt`, `/v1/policy`), see `ENABLE_EXTERNAL_API_SURFACE`, `ENABLE_MCP`, `EXTERNAL_POLICY_FILE` (template: [`external_policy.example.json`](./external_policy.example.json)), `TRUSTED_PROXY_IPS`, `TRUSTED_PWA_PROXY_IPS`, `ALLOW_LEGACY_KNOWN_CONSUMERS`, and `MCP_REQUIRE_API_KEY_FOR_FOREIGN` in [`.env.example`](./.env.example), plus the optional external proxy template in [`deploy/api-proxy/README.md`](./deploy/api-proxy/README.md) and [`PUBLIC_USAGE_POLICY.txt`](./PUBLIC_USAGE_POLICY.txt).

---

### 🧪 Running Tests & Checks

```bash
pytest
ruff check app tests
pyright
```

---

### 📦 Docker (Production)

```bash
docker compose build middle
docker compose up -d middle
docker compose logs -f middle
```

---

### ⚖️ License & Legal

Under the [IBB Open Data License](https://data.ibb.gov.tr/license):
> **Contains public sector information licensed under CC BY 4.0.**  
Full Data & Privacy Policy: [English policy](docs/PRIVACY_POLICY.en.md) · [Türkçe politika](docs/PRIVACY_POLICY.md)

