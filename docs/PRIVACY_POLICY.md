# İETT Middle Gizlilik Politikası ve KVKK Aydınlatma Metni

**Son güncelleme:** 20 Aralık 2026  
**Kapsam:** `iett.pcislocked.net`, `iettapi.pcislocked.net` ve pcislocked tarafından barındırılan iett-middle hizmeti

Bu metin, açık kaynaklı iett-middle hizmetinin ve ona bağlanan İETT PWA'nın kişisel veri işleme sınırlarını açıklar. Proje resmi İETT uygulaması değildir. Bu metin barındırılan hizmet içindir. iett-middle'ı kendi altyapınızda çalıştırırsanız, kendi kurulumunuzun veri sorumlusu, log yöneticisi ve saklama kararlarını siz belirlersiniz. Metin genel bilgilendirmedir, hukuki danışmanlık veya resmi KVKK/GDPR uygunluk sertifikası değildir.

## 1. Veri sorumlusu ve iletişim

Barındırılan hizmet bakımından veri sorumlusu pcislocked'dır. İETT, İBB, harita sağlayıcıları ve hizmete veri sağlayan diğer upstream kuruluşlar kendi sistemlerindeki işleme bakımından bağımsız veri sorumlusu olabilir. KVKK, GDPR veya bu politika hakkında sorular, erişim/silme talepleri ve güvenlik bildirimleri için [legal@pcislocked.net](mailto:legal@pcislocked.net) adresine yazın. Bu adres hukuki ve gizlilik iletişimidir. Başvuruda yalnızca güvenli yanıt için gerekli asgari bilgiyi paylaşın.

## 2. PWA, API ve ayrı kurulumlar

- PWA, durak, hat, araç, duyuru ve tarife verisini barındırılan iett-middle API'sinden ister.
- Middle, İETT, İBB ve ilgili resmi transit kaynaklarından gelen verileri sınırlı TTL ile önbellekleyebilir.
- İett-hacs Home Assistant entegrasyonu PWA'dan ayrıdır ve Home Assistant makinesinden upstream uçlara doğrudan bağlanabilir. Ayrı açıklama için [HACS politikasına](https://github.com/pcislocked/iett-hacs/blob/master/docs/PRIVACY_POLICY.md) bakın.
- REST ve MCP tüketicileri için X-API-Key ve kota kuralları [public usage policy](../PUBLIC_USAGE_POLICY.txt) içinde açıklanır.

## 3. Toplanan ve işlenen veri kategorileri

| Veri kategorisi | Toplama yöntemi ve kaynak | Amaç | KVKK/GDPR dayanağı, uygulanabildiği ölçüde |
|---|---|---|---|
| Tarayıcı tercihleri, favoriler, sabitlenen duraklar ve geçmiş | PWA tarafından kullanıcının tarayıcısına yazılır | Talep edilen yerel deneyimi sürdürmek | Talep edilen hizmet ve meşru menfaat |
| Yaklaşık konum | Kullanıcının izin verdiği tarayıcı konum istemi | Yakındaki durakları bulmak | Rıza ve gerektiğinde talep edilen hizmet |
| Durak, hat, araç, yön ve tarife sorguları | Kullanıcı eylemi sonucu oluşan HTTPS isteği | Transit yanıtı üretmek | Talep edilen hizmet ve meşru menfaat |
| IP, zaman, yol, durum, istemci/tarayıcı ve sınırlı güvenlik alanları | Ağ geçidi, WAF ve sunucu erişim logları | Hizmet sürekliliği, hız sınırı, kötüye kullanım ve olay incelemesi | Bilgi güvenliği, meşru menfaat ve yasal yükümlülük |
| X-API-Key ve kota bilgisi | Dış API başvurusu ve gelen isteğin anahtarı | Uygulama bazlı düşük hacimli erişim ve kaynak koruması | Meşru menfaat ve güvenlik |
| E-posta ve başvuru içeriği | Kullanıcının doğrudan gönderdiği iletişim | Destek, veri sahibi başvurusu ve uyuşmazlık yönetimi | Talebin yerine getirilmesi, yasal yükümlülük ve meşru menfaat |

Hassas veri istemiyoruz. Yedek, API başvurusu veya destek iletisinde gereksiz kimlik, sağlık, finans ya da başka hassas veri göndermeyin.

## 4. Konum ve sıcak dizin davranışı

Yakındaki durak sorgusunda yaklaşık koordinatlar iett-middle'a gönderilir. Middle önce güncel yerel durak dizininde hesaplama yapar. Gerekli veri yerel sıcak dizinde yoksa veya yenilenmesi gerekiyorsa sorgu, sonucu üretmek için İETT'nin ilgili kaynağına iletilebilir. Konum geçmişi veya kullanıcı profili oluşturulmaz. Konum isteğe bağlıdır. PWA kullanıcısı izni reddedebilir, sahte konum seçebilir veya haritadan nokta seçebilir.

## 5. Hosted erişim kayıtları ve güvenlik

`iett.pcislocked.net` ve `iettapi.pcislocked.net` isteklerinde IP veya ağ geçidi istemci adresi, zaman, URL yolu, HTTP metodu, durum kodu, tarayıcı/protokol bilgisi, istek kimliği, kota alanları ve güvenlik incelemesi için sınırlı teknik veriler görülebilir. Bunlar hizmeti işletmek, İETT/İBB upstream kaynaklarını korumak, DDoS ve bot saldırılarını önlemek, hız/kota uygulamak, hataları teşhis etmek ve olayları incelemek için işlenir. Reklam veya davranışsal profil oluşturma amacıyla kullanılmaz.

Rutin güvenlik logları aktif barındırma, WAF ve gözlemleme yapılandırmasına göre tutulur. Bu hizmet için hedeflenen rutin süre en fazla 14 gündür. Yasal yükümlülük, devam eden güvenlik incelemesi, kötüye kullanım olayı veya uyuşmazlık daha uzun saklamayı gerektirebilir. Amaç sona erdiğinde kayıtlar silinir veya anonimleştirilir. Barındırma, WAF, gözlemleme ve log yönetimi sağlayıcıları yalnızca hizmeti işletmek ve güvenceye almak için gerekli ölçüde işleyebilir. Kenar güvenlik katmanı zorunlu teknik çerez veya benzeri güvenlik belirteci kullanırsa bu belirteç reklam amacı taşımaz.

## 6. Transit, harita ve diğer sağlayıcılar

Middle, İETT, İBB ve ilgili resmi transit kaynaklarından veri alır ve upstream yükünü azaltmak için sınırlı süreli önbellek kullanır. İETT ve İBB kendi sistemlerindeki erişim kayıtları bakımından bağımsız veri sorumlusu olabilir. Harita karoları PWA tarayıcısından seçilen sağlayıcıya doğrudan gider. Standart görünümde CARTO/OpenStreetMap tabanlı, uydu görünümünde Esri World Imagery karoları kullanılabilir. Sağlayıcının kendi IP, karo ve çerez politikası geçerlidir.

## 7. Paylaşım, işleyenler ve yurt dışı aktarımı

Veriler yalnızca İETT/İBB verisini almak, barındırma ve ağ geçidini işletmek, güvenlik/gözlemleme sağlamak, usulüne uygun yasal talebi karşılamak, kötüye kullanımı incelemek veya hakları korumak için gerekli ölçüde paylaşılır. Barındırma, WAF, güvenlik, izleme ve log sağlayıcıları hizmet koşulları kapsamında işleyen olarak görev yapabilir. Bazı sağlayıcılar Türkiye veya AEA dışında çalışabilir. Gerekli aktarımda yürürlükteki mevzuatın yurt dışı aktarım şartı ve uygun sözleşmesel/diğer güvence değerlendirilir. Veri satılmaz veya pazarlama için kiralanmaz.

## 8. Saklama ve silme

| Veri | Saklama yaklaşımı |
|---|---|
| PWA yerel kayıtları | Kullanıcı/tarayıcı silene veya PWA sıfırlanana kadar |
| Transit önbelleği | Endpoint'e göre sınırlı TTL |
| Hosted güvenlik erişim logları | Aktif yapılandırmaya göre, hedeflenen rutin üst süre 14 gün |
| X-API-Key ve kota kayıtları | Kaynak koruması ve güvenlik için gereken süre |
| Destek ve KVKK/GDPR yazışmaları | Talebi, güvenliği ve yasal yükümlülüğü karşılamak için gereken süre |

Tarayıcıdaki veriler PWA Ayarlar sıfırlaması veya tarayıcı kontrolleriyle silinebilir. Sunucu kaydı veya başvuru verisinin silinmesi/anonimleştirilmesi için legal@pcislocked.net adresine yazın.

## 9. Dış API anahtarları

X-API-Key, başvuran uygulama ve izin verilen kota ile ilişkilendirilebilir. Amaç açık veriyi kapatmak değildir. Kontrolsüz kazıma ve tekrar döngülerinin upstream IP engeli veya hız kısıtı doğurmasını önleyerek yolcular ve topluluk geliştiricileri için ücretsiz, sürdürülebilir erişimi korur. Anahtarları tarayıcı koduna, herkese açık depoya veya URL'ye koymayın.

## 10. Çocuklar ve otomatik karar verme

Hizmet çocuklara yönelik hesap veya profil hizmeti değildir ve bilerek çocuklardan veri istemez. Yanlışlıkla gönderilen çocuk verisi için legal@pcislocked.net adresine başvurun. Hizmet kullanıcılar hakkında hukuki veya benzer önemli sonuç doğuran otomatik karar vermez. Bot, hız ve güvenlik kontrolleri yalnızca hizmeti korumak için erişimi sınırlayabilir.

## 11. KVKK ve GDPR hakları

KVKK kapsamında verinin işlenip işlenmediğini öğrenme, amaç ve aktarılan kişileri öğrenme, bilgi isteme, düzeltme, şartları varsa silme/yok etme/anonimleştirme, ilgili kişilere bildirim, münhasıran otomatik analize itiraz ve kanuna aykırı işleme nedeniyle zarar giderimi hakları bulunabilir. GDPR uygulanıyorsa erişim, düzeltme, silme, kısıtlama, itiraz, uygulanabildiği ölçüde taşınabilirlik, rızayı geri çekme ve yetkili denetim makamına şikâyet hakları da uygulanabilir. Başvurular legal@pcislocked.net adresine yapılır, orantılı kimlik doğrulamasıyla ve yürürlükteki sürelerde yanıtlanır.

## 12. Değişiklikler

Hizmet, sağlayıcılar veya mevzuat değiştiğinde bu metin güncellenir. Üstteki tarih, önemli değişikliklerde yenilenir.
