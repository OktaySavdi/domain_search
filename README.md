# Domain takibi

Günde iki kez (13:30 ve 01:30 UTC) listeyi günceller, tüm domainlerin bitiş tarihini ve durumunu sorgular, gerekirse ntfy bildirimi yollar. Silinmek üzere olan domainler ayrıca 10 dakikada bir kontrol edilir (.com/.net silinmeleri her gün 12:00 UTC'de başlar). Python 3.9+, ek paket gerekmez.

## Liste nasıl oluşuyor
Skor = ün (Tranco trafik sırası) + isim kalitesi (kısa ad, .com, `lists/premium.txt` içindeki jenerik isimler). Rakam/tire ve CDN/DNS gibi altyapı adları puan kaybeder. En yüksek skorlu 1000 domain izlenir. Bitişi yakın veya kritik durumdaki domain, sıradan düşse bile izlenir.

- `lists/brands.txt`: en büyük şirket ve markalar, her zaman izlenir
- `lists/watchlist.txt`: her zaman izlenir
- `lists/exclude.txt`: hiç izlenmez
- `lists/premium.txt`: değerli jenerik isimler

## Bildirimler
`config.ini` içindeki `alerts` hangi türlerin gönderileceğini belirler. Şu an `available` (boşa düştü) ve `pending` (silinmek üzere) açık, haftalık özet kapalı. Desteklenen türler:

- Bitişe 30, 14, 7, 3, 1 gün kala (günlük tek mesajda toplanır)
- Kurtarma dönemi, silinmek üzere, boşa düştü: acil öncelik
- Askıya alınma (hold): yüksek öncelik
- Pazartesi haftalık özet; script hata alırsa uyarı

## Güvenlik ağları
- Silinme aşamasında olmayan 3+ domain aynı anda kayıtsız görünürse arıza sayılır: boşa düştü bildirimi yerine tek uyarı gider.
- Bir domain 3 gündür sorgulanamıyorsa bir kez bildirilir.
- Ayda bir "çalışıyor" mesajı gelir. `config.ini` içindeki `ping_url` doldurulursa (ör. healthchecks.io) sunucu tamamen kapansa bile haber alırsın.

## Komutlar
    python3 domainwatch.py upcoming --days 60
    python3 domainwatch.py list -n 100
    python3 domainwatch.py add ornek.com
    python3 domainwatch.py exclude ornek.com
    python3 domainwatch.py check ornek.com
    python3 domainwatch.py test
    python3 domainwatch.py run
    python3 domainwatch.py watch            # yalnızca silinmek üzere olanlar

## Servis
    ln -s /opt/domain_search/systemd/domainwatch* ~/.config/systemd/user/
    systemctl --user daemon-reload && systemctl --user enable --now domainwatch.timer domainwatch-watch.timer
    sudo journalctl _SYSTEMD_USER_UNIT=domainwatch.service   # loglar
    systemctl --user list-timers            # sonraki çalışma

Ayarlar `config.ini` içinde. Topic adı parola gibidir: bilen herkes okuyabilir.
