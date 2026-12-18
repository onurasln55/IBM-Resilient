# SOAR Playbook Hata Monitörü

IBM SOAR'da hata veren playbook çalıştırmalarını bulur ve mail ile raporlar.

## Nasıl çalışır

1. Son `lookback_minutes` dakikada hata veren playbook çalıştırmalarını SOAR API'sinden çeker.
2. Her biri için hangi adımda ve hangi mesajla hata verdiğini bulur.
3. Hepsini tek bir özet mailde gönderir: playbook bazında hata sayısı ve her hatanın detayı, incident bağlantısıyla.
4. İstenirse (`action = incident`) hatalar için SOAR'da ayrıca bir incident açar ve kaynak incident'a not düşer.

Daha önce raporlanan hatalar `state_file` dosyasında tutulur, aynı hata ikinci kez gönderilmez. Adında `test` geçen playbook'lar varsayılan olarak atlanır.

## Ne gerekir

- Python 3 ve `requests`
- SOAR'da playbook çalıştırmalarını okuyabilen bir API anahtarı
- Mail atabileceği bir SMTP sunucusu
- `pb_monitor.ini.ornek` dosyasını `pb_monitor.ini` olarak kopyalayıp doldurmak

## Çalıştırma

```bash
python3 soar_pb_monitor.py -c pb_monitor.ini --dry-run        # mail atmaz, sadece loglar
python3 soar_pb_monitor.py -c pb_monitor.ini                  # gerçek çalıştırma
python3 soar_pb_monitor.py -c pb_monitor.ini --list-statuses  # SOAR'daki status değerlerini gösterir
```

Düzenli çalışması için cron'a eklenir. Örnek ini `lookback_minutes = 1440` (24 saat) olduğu için günde bir, sabah 08:00'de:

```
0 8 * * * cd /opt/pb_monitor && python3 soar_pb_monitor.py -c pb_monitor.ini
```

`state.json` ve `pb_monitor.log` çalıştırılan dizine yazılır, bu yüzden cron'da önce `cd` yapılır.
