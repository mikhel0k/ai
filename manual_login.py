from playwright.sync_api import sync_playwright


def login_manually(url):
    with sync_playwright() as p:
        browser = p.chromium.launch_persistent_context(
            user_data_dir="./user_data",
            headless=False,
            channel="chrome",  # ИСПОЛЬЗУЕМ РЕАЛЬНЫЙ CHROME, а не Chromium
            args=[
                "--disable-blink-features=AutomationControlled",  # Прячем флаг автоматизации
                "--disable-infobars"  # Убираем плашку "Браузером управляет тестовое ПО"
            ],
            viewport={"width": 1280, "height": 800}
        )
        page = browser.pages[0]

        # Обманываем проверки веб-драйвера на уровне JS
        page.add_init_script("""
            Object.defineProperty(navigator, 'webdriver', {
                get: () => undefined
            })
        """)

        page.goto(url)

        print("🛑 Браузер открыт! Пробуй логиниться.")
        input("👉 Когда закончишь, нажми Enter в терминале...")

        browser.close()


if __name__ == "__main__":
    login_manually("https://mail.google.com")