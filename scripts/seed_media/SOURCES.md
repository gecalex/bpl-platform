# Демо-фото БПЛ: источники и лицензии

Файлы в `scripts/seed_media/` используются только `scripts/seed_demo.py` для наполнения
демонстрационного стенда. Это настоящие фотографии техники с Викисклада (Wikimedia Commons),
распространяемые под свободными лицензиями; ничего личного или секретного в них нет.

Обработка всех файлов перед добавлением в репозиторий: приведены к 4:3 (1200×900) —
фото вписано по центру, поля заполнены размытой копией фона; пережаты в JPEG (quality 84),
исходные метаданные (EXIF/GPS) удалены. Для фото находки `finding-jcb-domededovo.jpg`
демо-EXIF (`DemoCamera`, координаты) добавляется уже на этапе сидирования, чтобы показать
очистку копии при передаче заказчику.

## Объявления

| Файл | Что на фото | Источник (Wikimedia Commons) | Автор | Лицензия |
|---|---|---|---|---|
| `listings/jcb-3cx.jpg` | Экскаватор-погрузчик JCB 3CX ECO, ВДНХ, Москва | [JCB 3CX ECO backhoe loader at VDNKh, Moscow.jpg](https://commons.wikimedia.org/wiki/File:JCB_3CX_ECO_backhoe_loader_at_VDNKh,_Moscow.jpg) | Dmitry Ivanov | [CC BY-SA 4.0](https://creativecommons.org/licenses/by-sa/4.0) |
| `listings/ivanovets-ks-45717.jpg` | Автокран Ивановец КС-45717 (25 т) на шасси КамАЗ | [2015.05.28 ks--45717 kamaz-53228.jpg](https://commons.wikimedia.org/wiki/File:2015.05.28_ks--45717_kamaz-53228.jpg) | Alexey8601 | [CC BY-SA 4.0](https://creativecommons.org/licenses/by-sa/4.0) |
| `listings/kamaz-6520.jpg` | Самосвал КамАЗ 6520, Москва | [KamAZ-6520 dump truck in Moscow.jpg](https://commons.wikimedia.org/wiki/File:KamAZ-6520_dump_truck_in_Moscow.jpg) | Dmitry Ivanov | [CC BY-SA 4.0](https://creativecommons.org/licenses/by-sa/4.0) |
| `listings/manitou-mlt-625.jpg` | Телескопический погрузчик Manitou MLT 625 | [2026.08.28 Телескопический погрузчик Manitou MLT 625 … 03.jpg](https://commons.wikimedia.org/wiki/File:2026.08.28_Телескопический_погрузчик_Manitou_MLT_625_Чижевичи,_Солигорский_район,_Минская_область_03.jpg) | Tess Mattew | [CC BY-SA 4.0](https://creativecommons.org/licenses/by-sa/4.0) |

## Фото находок (демо)

| Файл | Что на фото | Источник (Wikimedia Commons) | Автор | Лицензия |
|---|---|---|---|---|
| `findings/finding-jcb-domededovo.jpg` | JCB 3CX на улице (для находки FD-1) | [JCB 3CX backhoe (1).jpg](https://commons.wikimedia.org/wiki/File:JCB_3CX_backhoe_(1).jpg) | hodihu | [CC BY 2.0](https://creativecommons.org/licenses/by/2.0) |
| `findings/finding-crane-shushary.jpg` | Автокран Ивановец 25 т (для находки FD-2) | [2015.05.25 ks--45717 kamaz-43118(1).jpg](https://commons.wikimedia.org/wiki/File:2015.05.25_ks--45717_kamaz-43118(1).jpg) | Alexey8601 | [CC BY-SA 4.0](https://creativecommons.org/licenses/by-sa/4.0) |
| `findings/finding-kamaz-ekb.jpg` | Самосвал КамАЗ 6520 (для находки FD-3) | [Самосвал Камаз-6520.jpg](https://commons.wikimedia.org/wiki/File:Самосвал_Камаз-6520.jpg) | Алексей ААВ | [CC0 1.0](https://creativecommons.org/publicdomain/zero/1.0/) |
| `findings/finding-jcb-yuzhny-port.jpg` | JCB 3CX на грунте (для находки FD-4) | [JCB 3CX backhoe loader.jpg](https://commons.wikimedia.org/wiki/File:JCB_3CX_backhoe_loader.jpg) | Andrey Butko | [CC BY-SA 3.0](https://creativecommons.org/licenses/by-sa/3.0) |

## Замечания

- Это учебный прототип; фото подобраны для презентации и не привязаны к вымышленным
  объявлениям (модели, цвета, номера в демо-данных вымышленные; цвет в демо обновлён под фото:
  автокран — жёлтый, погрузчик Manitou — красный).
- При публикации демо-стенда в открытый доступ сохраняйте ссылки на источники и лицензии
  (CC BY / CC BY-SA требуют указания автора и лицензии).
