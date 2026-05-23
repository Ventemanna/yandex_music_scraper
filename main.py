import asyncio
import time
from pathlib import Path

from playwright.async_api import async_playwright

from config import PLAYLIST_URL
TRACK_LIMIT = None  # None = собрать все треки до конца.
AUTH_TIMEOUT = 10 * 60  # секунд
SCROLL_PAUSE = 1.2  # секунд между прокрутками
MAX_IDLE_ITERATIONS = 5  # сколько прокруток без новых треков считать концом списка

BASE_DIR = Path(__file__).parent
PROFILE_DIR = str(BASE_DIR / "chrome_profile")
OUTPUT_FILE = BASE_DIR / "tracks.txt"


async def wait_for_auth(page) -> bool:
    """Ждёт авторизации пользователя. Возвращает True если авторизован."""
    selector = 'button[aria-label="Ваш профиль"]'

    # Проверяем сразу
    try:
        el = page.locator(selector)
        if await el.count() > 0:
            return True
    except Exception:
        pass

    print("Не авторизован. Войдите в аккаунт в открывшемся браузере.")
    print(f"Ожидание до {AUTH_TIMEOUT // 60} минут...")

    deadline = time.time() + AUTH_TIMEOUT
    while time.time() < deadline:
        await asyncio.sleep(5)
        try:
            el = page.locator(selector)
            if await el.count() > 0:
                print("Авторизация успешна!")
                return True
            remaining = int(deadline - time.time())
            print(f"  Ждём авторизации... осталось {remaining} сек")
        except Exception:
            pass

    return False


async def collect_visible_tracks(page) -> list[tuple[int, str, str]]:
    """Собирает видимые треки. Возвращает список (index, artist, title)."""
    tracks = await page.evaluate("""
        () => {
            const results = [];
            const containers = document.querySelectorAll('div[data-index]');
            for (const container of containers) {
                const trackEl = container.querySelector('.CommonTrack_root__i6shE');
                if (!trackEl) continue;

                const index = parseInt(container.getAttribute('data-index'), 10);

                const titleEl = trackEl.querySelector('.Meta_title__GGBnH');
                const title = titleEl ? titleEl.textContent.trim() : '';

                const artistEls = trackEl.querySelectorAll('.Meta_artistCaption__JESZi');
                const artists = Array.from(artistEls).map(el => el.textContent.trim()).join(', ');

                if (title && artists) {
                    results.push([index, artists, title]);
                }
            }
            return results;
        }
    """)
    return tracks


async def scroll_down(page):
    """Прокручивает список треков вниз.

    Яндекс.Музыка использует виртуальный список с внутренней прокруткой.
    Стратегия: прокрутить внутренний скроллируемый контейнер,
    а если его нет — вызвать scrollIntoView на последнем треке.
    """
    scrolled = await page.evaluate("""
        () => {
            // Ищем скроллируемый контейнер, содержащий треки
            const track = document.querySelector('div[data-index]');
            if (!track) return false;

            let el = track.parentElement;
            while (el && el !== document.body) {
                const style = window.getComputedStyle(el);
                const overflow = style.overflow + style.overflowY;
                if (overflow.includes('auto') || overflow.includes('scroll')) {
                    el.scrollBy(0, el.clientHeight * 0.8);
                    return true;
                }
                el = el.parentElement;
            }
            return false;
        }
    """)

    if not scrolled:
        # Запасной вариант: скроллим последний трек в видимую область
        last = page.locator("div[data-index]").last()
        await last.scroll_into_view_if_needed()


async def scrape_tracks(page) -> tuple[list[str], set[int]]:
    """Основной цикл сбора треков с прокруткой."""
    seen_indices: set[int] = set()
    tracks: list[str] = []
    idle_count = 0

    print("Начинаю сбор треков...")

    # Ждём первоначальной загрузки
    await page.wait_for_selector('.CommonTrack_root__i6shE', timeout=15000)
    await asyncio.sleep(1.0)

    while True:
        visible = await collect_visible_tracks(page)
        new_found = 0

        for index, artists, title in visible:
            if index in seen_indices:
                continue

            seen_indices.add(index)
            line = f"{artists} - {title}"
            tracks.append(line)
            new_found += 1
            print(f"  [{len(tracks):4d}] {line}")

            # Проверка лимита
            if TRACK_LIMIT and len(tracks) >= TRACK_LIMIT:
                print(f"\nДостигнут лимит {TRACK_LIMIT} треков.")
                return tracks, seen_indices

        if new_found == 0:
            idle_count += 1
            if idle_count >= MAX_IDLE_ITERATIONS:
                print("\nНовых треков нет — достигнут конец списка.")
                return tracks, seen_indices
        else:
            idle_count = 0

        await scroll_down(page)
        await asyncio.sleep(SCROLL_PAUSE)


async def main():
    async with async_playwright() as pw:
        print(f"Открываю браузер (профиль: {PROFILE_DIR})")
        context = await pw.chromium.launch_persistent_context(
            user_data_dir=PROFILE_DIR,
            headless=False,
            viewport={"width": 1280, "height": 900},
            locale="ru-RU",
        )

        page = await context.new_page()
        print(f"Загружаю плейлист: {PLAYLIST_URL}")
        await page.goto(PLAYLIST_URL, wait_until="domcontentloaded")
        await asyncio.sleep(2.0)

        authorized = await wait_for_auth(page)
        if not authorized:
            print("Ошибка: время ожидания авторизации истекло.")
            await context.close()
            return

        # Ждём полной загрузки плейлиста
        await asyncio.sleep(2.0)

        tracks, seen_indices = await scrape_tracks(page)

        # Проверяем пропуски индексов
        collected_indices = sorted(seen_indices)
        gaps = []
        for i in range(len(collected_indices) - 1):
            gap = collected_indices[i + 1] - collected_indices[i]
            if gap > 1:
                gaps.append((collected_indices[i] + 1, collected_indices[i + 1] - 1))
        if gaps:
            for start, end in gaps:
                print(f"  ВНИМАНИЕ: пропуск индексов {start}–{end} (треки #{start+1}–#{end+1})")
        else:
            print("Пропусков не обнаружено — все треки собраны подряд.")

        # Сохраняем результат
        OUTPUT_FILE.write_text("\n".join(tracks) + "\n", encoding="utf-8")
        print(f"Сохранено {len(tracks)} треков в {OUTPUT_FILE}")

        await context.close()


if __name__ == "__main__":
    asyncio.run(main())
