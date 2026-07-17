# SEO ZOND

**SEO ZOND** — це професійний десктопний інструмент (розроблений by Shafa.ua) для глибокого сканування веб-сайтів, збору метатегів, структури сайту та кастомного парсингу за допомогою XPath та штучного інтелекту.

![SEO ZOND](ui/icon.png)

## 📥 Як завантажити і запустити програму

Цей репозиторій містить **вихідний код** програми. Якщо ви не розробник і просто хочете користуватися програмою, вам **не потрібно** завантажувати ці файли.

**Щоб отримати готову програму (Windows):**
1. Перейдіть у розділ **[Deploy -> Releases](../../releases)** у лівому меню GitLab (або попросіть у розробника ZIP-архів).
2. Завантажте файл `SEO_ZOND.zip`.
3. Розархівуйте його у зручне місце на вашому комп'ютері.
4. Запустіть файл `SEO_ZOND.exe`. Програма відкриється автоматично! (Не потребує встановлення Python чи інших додатків).

---

## 💻 Для розробників (Як зібрати з коду)

Якщо ви хочете модифікувати програму або зібрати її для **macOS / Linux**, дотримуйтесь цих інструкцій:

### Вимоги
- Python 3.10+
- Встановлені бібліотеки з проекту

### Встановлення залежностей
```bash
pip install pywebview requests beautifulsoup4 lxml openpyxl google-generativeai pandas
```

### Запуск з коду
```bash
python main.py
```

### Збірка виконуваного файлу (.exe / .app)
Ми використовуємо `PyInstaller` для компіляції:
```bash
pip install pyinstaller
```

**Для Windows:**
```powershell
python -m PyInstaller --noconfirm --windowed --add-data "ui;ui" --collect-data certifi --icon "ui/icon.ico" --name SEO_ZOND main.py
```

**Для macOS:**
```bash
python3 -m PyInstaller --noconfirm --windowed --add-data "ui:ui" --icon "ui/icon.icns" --name SEO_ZOND main.py
```

Після збірки готова програма з'явиться у папці `dist/SEO_ZOND/`.
