# FMA21 Live Scoreboard

Дані з фехтувальних апаратів Uhlmann FMA21 у реальному часі, доступні з будь-якого комп'ютера у світі.

```
FMA21 ──RS485──▶ Raspberry Pi (edge) ──WebSocket──▶ Render (relay) ──SSE/JSON──▶ глядачі
  (одна доріжка)   локальне табло й /admin             публічний сайт
```

- **`edge/`** працює на Raspberry Pi (по одному на доріжку). Він читає FMA21 через USB-RS485, показує табло й адмін-панель у локальній мережі і надсилає стан на relay. З'єднання вихідне, тож прокидати порти на роутері не треба. Без інтернету локальне табло працює далі.
- **`relay/`** — публічний сервер на Render.com. Він приймає дані від усіх Pi і роздає їх глядачам.
- **`web/scoreboard.html`** — табло, спільне для edge і relay.

## Публічні адреси (relay)

| Адреса | Що віддає |
|---|---|
| `/` | список доріжок із живим рахунком |
| `/piste/<id>` | табло доріжки (для екранів, OBS) |
| `/api/state` | JSON усіх доріжок: `{"pistes": {"1": {...}, "2": {...}}}` |
| `/api/pistes/<id>/state` | JSON однієї доріжки (та сама схема, що й `/api/state` на Pi) |
| `/api/pistes/<id>/stream` | SSE-потік змін однієї доріжки |
| `/api/stream` | SSE-потік усіх доріжок: знімок `pistes`, далі `piste` при кожній зміні |

Кожна доріжка, крім полів FMA21 (`m1_*`, `m2_*`, `m3_*`, `timer_*`, `names`), має:
- `edge_online`: `false`, якщо Pi цієї доріжки зараз не на зв'язку;
- `last_seen`: час останнього повідомлення від Pi;
  Pi шле пінг щосекунди. Якщо 3 с нічого немає (кабель, живлення), доріжка стає offline; коректне відключення видно миттєво. Поріг змінюється змінною `EDGE_TIMEOUT` на Render.
- `piste_id`.

API відкрите для всіх, CORS дозволено.

## 1. Розгортання relay на Render

1. Зареєструйтесь на [render.com](https://render.com) через GitHub і дайте доступ до репозиторію `fencing_data`. Репозиторій приватний, тож доступ потрібно надати явно.
2. **New → Blueprint** → оберіть репозиторій → **Apply**. Render прочитає [render.yaml](render.yaml) і створить сервіс `fma21-relay` на безкоштовному плані з регіоном Frankfurt.
3. Відкрийте **fma21-relay → Environment** і скопіюйте значення `RELAY_TOKEN`. Render згенерував його сам. Цей токен знадобиться для кожного Pi.
4. Запишіть адресу сервісу, наприклад `https://fma21-relay.onrender.com`. Якщо назва вже зайнята, Render додасть суфікс.

**Free vs Starter.** Безкоштовний сервіс засинає після ~15 хв без запитів, а перший запит після сну чекає ~1 хв. Поки хоч один Pi на зв'язку, сервіс не засинає. На час турніру перемкніть план: **Settings → Instance Type → Starter**. Код міняти не треба.

Після кожного push у `main`, який змінює `relay/`, `web/` або `render.yaml`, Render сам розгортає нову версію. Pi перепідключаються автоматично.

## 2. Налаштування Raspberry Pi (Debian / Raspberry Pi OS)

```bash
sudo apt update
sudo apt install git python3-flask python3-serial python3-websocket

# Репозиторій приватний: потрібен токен GitHub з правом читання
# (Settings → Developer settings → Fine-grained tokens → Contents: Read-only)
git clone https://github.com/Oleksandr-Kovtun/fencing_data.git ~/fencing_data
```

Запуск як сервіс:

```bash
# fma21.service розрахований на користувача "admin" і шлях /home/admin/fencing_data;
# якщо у вас інший — виправте User= і шляхи у файлі
sudo cp ~/fencing_data/edge/fma21.service /etc/systemd/system/
sudo systemctl daemon-reload
sudo systemctl enable --now fma21
```

### Налаштування доріжки через /admin

Відкрийте `http://<pi>:5000/admin` → блок **Internet relay (Render) & settings**:

| Поле | Значення |
|---|---|
| Piste ID | номер доріжки, унікальний для кожного Pi (`1`, `2`, `A`, `final`…; латиниця, цифри, `-`, `_`) |
| Relay address | адреса сервісу з Render, можна вставити як є: `https://fma21-relay.onrender.com` |
| Relay token | `RELAY_TOKEN` з Render (Environment). Порожнє поле = залишити збережений |
| Serial port | порт, який відкривається автоматично при старті |
| Send live data to the relay | вимкніть, щоб Pi працював лише локально |

**Save & apply** записує файл `/var/lib/fma21/fma21.env` і одразу перепідключається до relay; перезапускати сервіс не потрібно. Новий порт RS485 застосовується при наступному старті (або одразу — кнопкою **Connect** вище).

Токен ніколи не повертається на сторінку (видно лише останні 4 символи). Якщо змінити адресу relay на інший сервер, токен потрібно ввести заново — збережений не буде відправлено на нову адресу.

Можна також відредагувати файл вручну (формат — [edge/fma21.env.example](edge/fma21.env.example)) і виконати `sudo systemctl restart fma21`. Значення з цього файлу мають пріоритет над змінними оточення та `/etc/fma21.env`.

```bash
journalctl -u fma21 -f          # лог: "Uplink connected to wss://…/ingest/1"
```

Локально на Pi:
- `http://<pi>:5000/` — табло;
- `http://<pi>:5000/admin` — порт RS485, імена спортсменів, налаштування доріжки і статус зв'язку з relay, з посиланням на публічне табло.

Оновлення: `cd ~/fencing_data && git pull && sudo systemctl restart fma21`.

### Кілька доріжок
На кожному Pi ставиться той самий код і той самий токен, а Piste ID (`FMA21_PISTE_ID`) у кожного свій (`1`, `2`, `3`, `A`, `final`…; дозволені лише латинські літери, цифри, `-` і `_`). Нова доріжка з'являється на `/` relay, щойно її Pi підключиться.

## Тести

```bash
# edge: лише стандартна бібліотека + pyserial (Flask-тести пропускаються без Flask)
cd edge && python3 -m unittest discover -s tests -t .

# relay + наскрізний тест (справжній uvicorn + uplink)
pip install -r relay/requirements.txt httpx websocket-client pyserial
python3 -m unittest discover -s relay/tests -t relay
```

## Локальний запуск relay

```bash
pip install -r relay/requirements.txt
RELAY_TOKEN=dev uvicorn app:app --app-dir relay --port 8000

# у іншому терміналі — edge, що шле на локальний relay
cd edge && FMA21_RELAY_URL=ws://127.0.0.1:8000/ingest FMA21_RELAY_TOKEN=dev python3 app.py
# → http://127.0.0.1:8000/piste/1
```
